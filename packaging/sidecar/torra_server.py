"""Entry point for the ``torra-server`` sidecar binary.

The desktop shell expects the Torra web UI + write API on
http://127.0.0.1:8765/. This binary is that server, frozen with
PyInstaller (see torra-server.spec) and bundled next to the Tauri
app as an ``externalBin`` by the release workflow.

Behaviour:
    torra-server                 -> serve on 127.0.0.1:8765 (default)
    torra-server serve --port N  -> explicit serve, extra flags pass
                                    through to ``torra serve``
    torra-server --help          -> CLI help (smoke-test friendly)
    torra-server <magnet> ...    -> one-shot playback CLI, as `torra`

Optional runtime deps (libtorrent, mpv) are NOT frozen in: the core
is stdlib-only and playback degrades with a clear DependencyError
when they are absent on the user's machine.
"""
from __future__ import annotations

import os
import sys


def _ensure_stdio() -> None:
    """Windowed (console=False) builds have sys.stdout/stderr = None
    on Windows; any print() would crash the server at startup.
    Point missing streams at devnull (the desktop shell captures
    real output through its own log file / null stdio)."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


_ensure_stdio()

from torrent_player.cli import main  # noqa: E402

if __name__ == "__main__":
    argv = sys.argv[1:]
    if not argv:
        argv = ["serve"]
    raise SystemExit(main(argv))
