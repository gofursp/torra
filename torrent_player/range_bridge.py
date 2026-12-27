"""Local HTTP range bridge: translates player range requests into
piece demand. The player sees a slow local server, never an error,
while pieces are fetched. This is the core addon-style trick.
"""
from __future__ import annotations

import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol


class PieceStore(Protocol):
    file_length: int
    piece_length: int

    def read_range(self, start: int, end: int,
                   timeout: float = 30.0) -> bytes:
        """Bytes [start, end] inclusive; blocks until pieces arrive."""
        ...

    def demand(self, start: int, end: int) -> None:
        """Signal that this byte range is wanted now (seek / playhead)."""
        ...


_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def parse_range(header: str | None, length: int) -> tuple[int, int] | None:
    """Return inclusive (start, end) or None for a full-body request.
    Raises ValueError for unsatisfiable ranges."""
    if not header:
        return None
    m = _RANGE.match(header.strip())
    if not m:
        raise ValueError("malformed Range header")
    start_s, end_s = m.groups()
    if start_s == "" and end_s == "":
        raise ValueError("empty Range")
    if start_s == "":  # suffix range: last N bytes
        n = int(end_s)
        if n == 0:
            raise ValueError("zero suffix range")
        return (max(0, length - n), length - 1)
    start = int(start_s)
    end = int(end_s) if end_s else length - 1
    if start >= length or end < start:
        raise ValueError("range not satisfiable")
    return (start, min(end, length - 1))


def make_handler(store: PieceStore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Headers / first chunk must not wait on Nagle + delayed
        # ACK (notably slow on Windows loopback).
        disable_nagle_algorithm = True

        def log_message(self, *args):  # keep stdout clean
            pass

        def do_GET(self):
            self._serve(head_only=False)

        def do_HEAD(self):
            self._serve(head_only=True)

        def _serve(self, head_only: bool):
            length = store.file_length
            try:
                rng = parse_range(self.headers.get("Range"), length)
            except ValueError:
                try:
                    self.send_response(416)
                    self.send_header("Content-Range",
                                     f"bytes */{length}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except ConnectionError:
                    pass  # player went away (incl. WinError 10053)
                return
            start, end = rng if rng else (0, length - 1)
            store.demand(start, end)
            try:
                self.send_response(206 if rng else 200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Content-Length",
                                 str(end - start + 1))
                if rng:
                    self.send_header(
                        "Content-Range",
                        f"bytes {start}-{end}/{length}")
                self.end_headers()
            except ConnectionError:
                return  # player went away (incl. WinError 10053)
            if head_only:
                return
            # Stream in piece-sized chunks so playback starts as soon
            # as the first piece lands, not the whole range.
            pos = start
            while pos <= end:
                chunk_end = min(end, pos + store.piece_length - 1)
                data = store.read_range(pos, chunk_end)
                if not data:
                    break
                try:
                    self.wfile.write(data)
                except ConnectionError:  # incl. WinError 10053 abort
                    return  # player seeked away; demand() already moved
                pos += len(data)

    return Handler


class RangeBridge:
    """Serves one file from a PieceStore on 127.0.0.1, ephemeral port."""

    def __init__(self, store: PieceStore):
        self.store = store
        self._server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(store))
        # Daemon handler threads: stop() must not block joining a
        # keep-alive handler whose player has already vanished.
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None
        self._serving = False
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/stream"

    def start(self) -> str:
        """Start in a background thread; returns the stream URL.

        Idempotent while running. A stopped bridge cannot restart
        (its socket is closed), so that raises instead of hanging.
        """
        with self._lock:
            if self._stopped:
                raise RuntimeError("RangeBridge already stopped")
            if self._thread is None and not self._serving:
                self._thread = threading.Thread(
                    target=self._serve, daemon=True)
                self._thread.start()
        return self.url

    def _serve(self) -> None:
        self._serving = True
        try:
            # Short poll: shutdown() latency is bounded by it, and
            # the 0.5s default made every stop() feel hung.
            self._server.serve_forever(poll_interval=0.05)
        finally:
            self._serving = False

    def stop(self) -> None:
        """Stop serving; safe before start() and safe to repeat.

        shutdown() blocks forever if serve_forever never ran, so it
        is only called once a serve loop exists. The background
        thread is joined and verified dead before returning.
        """
        with self._lock:
            if self._stopped:
                return
            thread = self._thread
            if thread is not None or self._serving:
                self._server.shutdown()
            self._server.server_close()
            if thread is not None \
                    and thread is not threading.current_thread():
                thread.join(timeout=5)
                if thread.is_alive():
                    raise RuntimeError(
                        "RangeBridge thread did not stop within 5s")
            self._stopped = True
