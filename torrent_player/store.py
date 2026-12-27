"""In-memory piece store: zero disk writes, pieces evicted behind the
playhead. The libtorrent adapter fills it; tests fill it directly."""
from __future__ import annotations

import threading


class MemoryPieceStore:
    def __init__(self, file_length: int, piece_length: int,
                 file_offset: int = 0, on_demand=None):
        self.file_length = file_length
        self.piece_length = piece_length
        self.file_offset = file_offset
        self.on_demand = on_demand
        self._pieces: dict[int, bytes] = {}
        self._cond = threading.Condition()

    def put_piece(self, piece: int, data: bytes) -> None:
        with self._cond:
            self._pieces[piece] = data
            self._cond.notify_all()

    def have(self) -> set[int]:
        with self._cond:
            return set(self._pieces)

    def evict_before(self, byte_pos: int) -> int:
        """Drop pieces fully behind byte_pos; returns count evicted."""
        cutoff = (self.file_offset + byte_pos) // self.piece_length
        with self._cond:
            doomed = [p for p in self._pieces if p < cutoff]
            for p in doomed:
                del self._pieces[p]
        return len(doomed)

    def demand(self, start: int, end: int) -> None:
        if self.on_demand:
            self.on_demand(start, end)

    def read_range(self, start: int, end: int,
                   timeout: float = 30.0) -> bytes:
        out = bytearray()
        pos = start
        with self._cond:
            while pos <= end:
                abs_pos = self.file_offset + pos
                piece = abs_pos // self.piece_length
                within = abs_pos % self.piece_length
                data = self._pieces.get(piece)
                if data is None:
                    if not self._cond.wait(timeout):
                        raise TimeoutError(f"piece {piece} not arrived")
                    continue
                take = min(len(data) - within, end - pos + 1)
                if take <= 0:
                    raise ValueError(f"short piece {piece}")
                out += data[within:within + take]
                pos += take
        return bytes(out)
