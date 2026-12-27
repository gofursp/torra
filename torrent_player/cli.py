"""Torra CLI: torra <magnet> [--file-index N]

Torra is a lightweight streaming player (catalog + addons, in the
spirit of Stremio); this CLI drives its torrent playback core.
"""
from __future__ import annotations

import argparse
import threading
import time

from .adapters.libtorrent_adapter import LibtorrentEngine
from .adapters.mpv_adapter import play
from .range_bridge import RangeBridge


def main() -> None:
    ap = argparse.ArgumentParser(prog="torra")
    ap.add_argument("magnet")
    ap.add_argument("--file-index", type=int, default=0)
    args = ap.parse_args()

    engine = LibtorrentEngine(args.magnet, args.file_index)
    bridge = RangeBridge(engine.store)
    url = bridge.start()
    engine.apply_plan()

    stop = threading.Event()

    def pump_loop():
        while not stop.is_set():
            engine.pump()
            engine.apply_plan()
            time.sleep(0.25)

    threading.Thread(target=pump_loop, daemon=True).start()
    try:
        play(url).wait()
    finally:
        stop.set()
        bridge.stop()


if __name__ == "__main__":
    main()
