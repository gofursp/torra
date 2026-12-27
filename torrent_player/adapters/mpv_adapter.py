"""mpv adapter: hardware decode, big demuxer cache, no transcoding."""
from __future__ import annotations

import shutil
import subprocess

MPV_ARGS = [
    "--hwdec=auto-safe",          # GPU decode; CPU near idle
    "--cache=yes",
    "--demuxer-max-bytes=150MiB",  # absorb swarm speed variance
    "--demuxer-max-back-bytes=50MiB",
    "--cache-secs=60",
]


def play(url: str, extra: list[str] | None = None) -> subprocess.Popen:
    mpv = shutil.which("mpv")
    if not mpv:
        raise RuntimeError("mpv not installed (apt install mpv)")
    return subprocess.Popen([mpv, *MPV_ARGS, *(extra or []), url])
