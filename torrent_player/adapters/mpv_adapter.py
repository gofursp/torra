"""mpv adapter: hardware decode, big demuxer cache, no transcoding.

The mpv binary is located by
:func:`torrent_player.playback.find_mpv`: ``TORRA_MPV_PATH`` first,
then a bundled copy (PyInstaller bundle dir, next to the
executable/sidecar), and only then ``PATH`` -- so a packaged build
that ships mpv needs no manual install.
"""
from __future__ import annotations

import subprocess
import sys

from ..playback import MPV_PATH_ENV, find_mpv

MPV_ARGS = [
    "--hwdec=auto-safe",          # GPU decode; CPU near idle
    "--cache=yes",
    "--demuxer-max-bytes=150MiB",  # absorb swarm speed variance
    "--demuxer-max-back-bytes=50MiB",
    "--cache-secs=60",
]


def _missing_mpv_message() -> str:
    if sys.platform.startswith("win"):
        hint = ("install mpv from https://mpv.io/installation/ "
                "and add mpv.exe to PATH")
    elif sys.platform == "darwin":
        hint = "brew install mpv"
    elif sys.platform.startswith("linux"):
        hint = "sudo apt install mpv"
    else:
        hint = "install mpv from https://mpv.io/installation/"
    return ("mpv not found: no bundled mpv copy is present yet "
            f"(searched {MPV_PATH_ENV}, the PyInstaller bundle dir, "
            "and next to the executable/sidecar before PATH); "
            f"install with: {hint}")


def play(url: str, extra: list[str] | None = None) -> subprocess.Popen:
    mpv = find_mpv()
    if not mpv:
        raise RuntimeError(_missing_mpv_message())
    return subprocess.Popen([mpv, *MPV_ARGS, *(extra or []), url])
