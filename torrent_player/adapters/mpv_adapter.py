"""mpv adapter: hardware decode, big demuxer cache, no transcoding."""
from __future__ import annotations

import shutil
import subprocess
import sys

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
    return f"mpv not installed (install with: {hint})"


def play(url: str, extra: list[str] | None = None) -> subprocess.Popen:
    mpv = shutil.which("mpv")
    if not mpv:
        raise RuntimeError(_missing_mpv_message())
    return subprocess.Popen([mpv, *MPV_ARGS, *(extra or []), url])
