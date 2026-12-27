"""libtorrent adapter (optional dependency: python3-libtorrent).

Applies PieceScheduler plans via set_piece_deadline/piece_priority and
feeds finished pieces into MemoryPieceStore. Not imported by the core,
so the core stays testable without libtorrent installed.
"""
from __future__ import annotations

import time

try:
    import libtorrent as lt
except ImportError:  # pragma: no cover
    lt = None

from ..scheduler import PieceScheduler
from ..store import MemoryPieceStore


class LibtorrentEngine:
    def __init__(self, magnet: str, file_index: int = 0):
        if lt is None:
            raise RuntimeError(
                "libtorrent not installed (apt install python3-libtorrent)")
        self.session = lt.session({"listen_interfaces": "0.0.0.0:6881"})
        params = lt.parse_magnet_uri(magnet)
        params.save_path = "/tmp/torrent-player-cache"
        params.flags |= lt.torrent_flags.sequential_download
        self.handle = self.session.add_torrent(params)
        while not self.handle.status().has_metadata:
            time.sleep(0.1)
        info = self.handle.torrent_file()
        f = info.files().at(file_index)
        self.scheduler = PieceScheduler(
            piece_length=info.piece_length(),
            piece_count=info.num_pieces(),
            file_offset=f.offset, file_length=f.size)
        self.store = MemoryPieceStore(
            file_length=f.size, piece_length=info.piece_length(),
            file_offset=f.offset, on_demand=self._on_demand)
        self.handle.set_piece_deadline  # noqa: B018 - capability check

    def _on_demand(self, start: int, end: int) -> None:
        self.scheduler.seek(start)
        self.apply_plan()

    def apply_plan(self) -> None:
        have = self.store.have()
        for plan in self.scheduler.plan(have=have):
            self.handle.piece_priority(plan.piece, plan.priority)
            if plan.deadline_ms is not None:
                self.handle.set_piece_deadline(plan.piece, plan.deadline_ms)

    def pump(self) -> None:
        """Move finished pieces into the RAM store; call in a loop."""
        for piece in range(self.scheduler.piece_count):
            if self.handle.have_piece(piece) \
                    and piece not in self.store.have():
                data = self.handle.read_piece(piece)
                if data:
                    self.store.put_piece(piece, bytes(data))
