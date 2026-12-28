"""libtorrent adapter (optional dependency: libtorrent).

Applies PieceScheduler plans via set_piece_deadline/piece_priority and
feeds finished pieces into MemoryPieceStore. Not imported by the core,
so the core stays testable without libtorrent installed.

The module itself is located by
:func:`torrent_player.playback.load_libtorrent`:
``TORRA_LIBTORRENT_PATH`` first, then a bundled copy (PyInstaller
bundle dir, next to the executable/sidecar), and only then the
system Python packages -- so a packaged build that ships libtorrent
needs no manual install.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

from .. import playback as _playback
from ..playback import LIBTORRENT_PATH_ENV, load_libtorrent
from ..scheduler import PieceScheduler
from ..store import MemoryPieceStore

lt = load_libtorrent()

# Seconds to wait for magnet metadata before giving up.  A magnet
# with no reachable peers would otherwise block here forever.
DEFAULT_METADATA_TIMEOUT = 120.0


def _missing_libtorrent_message() -> str:
    if sys.platform.startswith("win"):
        hint = "pip install libtorrent"
    elif sys.platform == "darwin":
        hint = "brew install libtorrent-rasterbar"
    elif sys.platform.startswith("linux"):
        hint = "sudo apt install python3-libtorrent"
    else:
        hint = "pip install libtorrent"
    message = ("libtorrent not found: no bundled libtorrent copy "
               f"is present yet (searched {LIBTORRENT_PATH_ENV}, "
               "the PyInstaller bundle dir, and next to the "
               "executable/sidecar before the system Python "
               f"packages); install with: {hint}")
    load_error = _playback._libtorrent_load_error
    if isinstance(load_error, ModuleNotFoundError) \
            and load_error.name == "libtorrent":
        load_error = None  # simply absent, not broken
    if load_error is not None:
        # A copy was found but would not import (wrong arch, broken
        # shared library): say so instead of "not installed".
        message += f"; last import error: {load_error!r}"
    return message


class LibtorrentEngine:
    def __init__(self, magnet: str, file_index: int = 0, *,
                 save_path: str | None = None,
                 metadata_timeout: float | None
                 = DEFAULT_METADATA_TIMEOUT):
        self.session = None
        self.handle = None
        self.scheduler = None
        self.store = None
        self._closed = False
        if metadata_timeout is not None and (
                isinstance(metadata_timeout, bool)
                or not isinstance(metadata_timeout, (int, float))
                or metadata_timeout <= 0):
            raise ValueError(
                "metadata_timeout must be a positive number of "
                f"seconds or None: {metadata_timeout!r}")
        if lt is None:
            # Retry discovery: the env override / bundled copy may
            # only have appeared after this module was imported.
            globals()["lt"] = load_libtorrent()
        if lt is None:
            raise RuntimeError(_missing_libtorrent_message())
        if save_path is None:
            # Portable cache dir: the OS temp dir, not a hardcoded
            # POSIX path (which does not exist on Windows).
            save_path = os.path.join(tempfile.gettempdir(),
                                     "torrent-player-cache")
        self.save_path = save_path
        os.makedirs(save_path, exist_ok=True)
        try:
            self.session = lt.session(
                {"listen_interfaces": "0.0.0.0:6881"})
            params = lt.parse_magnet_uri(magnet)
            params.save_path = save_path
            params.flags |= lt.torrent_flags.sequential_download
            self.handle = self.session.add_torrent(params)
            self._wait_for_metadata(metadata_timeout)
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
        except BaseException:
            # Do not leave a live session/torrent behind when setup
            # fails partway (metadata timeout included).
            self.close()
            raise

    def _wait_for_metadata(self, timeout: float | None) -> None:
        deadline = None if timeout is None \
            else time.monotonic() + timeout
        while not self.handle.status().has_metadata:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError(
                    f"timed out after {timeout:g}s waiting for "
                    "torrent metadata (no reachable peers?)")
            time.sleep(0.1)

    def close(self) -> None:
        """Remove the torrent and drop the session. Idempotent."""
        if self._closed:
            return
        self._closed = True
        handle, self.handle = self.handle, None
        session, self.session = self.session, None
        if session is not None and handle is not None:
            remove = getattr(session, "remove_torrent", None)
            if callable(remove):
                try:
                    remove(handle)
                except Exception:
                    pass
        # Dropping the last session reference lets libtorrent tear
        # the session down; there is no explicit session close call.

    def __enter__(self) -> "LibtorrentEngine":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _on_demand(self, start: int, end: int) -> None:
        if self._closed or self.handle is None:
            return
        self.scheduler.seek(start)
        self.apply_plan()

    def apply_plan(self) -> None:
        if self._closed or self.handle is None:
            return
        have = self.store.have()
        for plan in self.scheduler.plan(have=have):
            self.handle.piece_priority(plan.piece, plan.priority)
            if plan.deadline_ms is not None:
                self.handle.set_piece_deadline(plan.piece, plan.deadline_ms)

    def pump(self) -> None:
        """Move finished pieces into the RAM store; call in a loop."""
        if self._closed or self.handle is None:
            return
        for piece in range(self.scheduler.piece_count):
            if self.handle.have_piece(piece) \
                    and piece not in self.store.have():
                data = self.handle.read_piece(piece)
                if data:
                    self.store.put_piece(piece, bytes(data))
