import os
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# Loopback test servers must bypass any http_proxy from the
# environment (urllib routes 127.0.0.1 through it unless NO_PROXY
# lists it; Windows CI images may also set a registry proxy).
for _var in ("NO_PROXY", "no_proxy"):
    _hosts = [h for h in os.environ.get(_var, "").split(",") if h]
    for _host in ("127.0.0.1", "localhost"):
        if _host not in _hosts:
            _hosts.append(_host)
    os.environ[_var] = ",".join(_hosts)

from torrent_player.range_bridge import (
    RangeBridge, make_handler, parse_range)
from torrent_player.scheduler import PieceScheduler
from torrent_player.store import MemoryPieceStore

PIECE = 1024
COUNT = 100
DATA = bytes(i % 251 for i in range(PIECE * COUNT))


def filled_store():
    store = MemoryPieceStore(len(DATA), PIECE)
    for p in range(COUNT):
        store.put_piece(p, DATA[p * PIECE:(p + 1) * PIECE])
    return store


class TestScheduler(unittest.TestCase):
    def setUp(self):
        self.s = PieceScheduler(PIECE, COUNT, file_length=len(DATA))
        self.s.set_bitrate(8_000_000)  # 1 MB/s

    def test_header_tail_first(self):
        plan = self.s.plan()
        self.assertEqual(plan[0].deadline_ms, 0)
        self.assertIn(COUNT - 1, [p.piece for p in plan])

    def test_deadlines_increase_with_distance(self):
        plan = [p for p in self.s.plan() if p.piece not in (0, COUNT - 1)]
        deadlines = [p.deadline_ms for p in plan]
        self.assertEqual(deadlines, sorted(deadlines))

    def test_priority_decays(self):
        plan = {p.piece: p.priority for p in self.s.plan()}
        self.assertEqual(plan[0], 7)
        self.assertLessEqual(min(plan.values()), 2)

    def test_seek_moves_window(self):
        self.s.seek(50 * PIECE)
        pieces = [p.piece for p in self.s.plan()]
        self.assertIn(50, pieces)
        self.assertNotIn(10, pieces)

    def test_have_excluded_and_throttle(self):
        plan = self.s.plan(have={0, 1, 2})
        self.assertFalse({0, 1, 2} & {p.piece for p in plan})
        self.assertTrue(self.s.throttle(200))
        self.assertFalse(self.s.throttle(30))

    def test_fast_swarm_widens_window(self):
        slow = self.s.buffer_window_bytes(download_bps=8_000_000)
        fast = self.s.buffer_window_bytes(download_bps=80_000_000)
        self.assertGreater(fast, slow)


class TestRange(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_range("bytes=0-99", 1000), (0, 99))
        self.assertEqual(parse_range("bytes=900-", 1000), (900, 999))
        self.assertEqual(parse_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(parse_range("bytes=0-99999", 1000), (0, 999))
        self.assertIsNone(parse_range(None, 1000))
        with self.assertRaises(ValueError):
            parse_range("bytes=1000-", 1000)

    def test_store_read_and_evict(self):
        store = filled_store()
        self.assertEqual(store.read_range(100, 5000), DATA[100:5001])
        self.assertGreater(store.evict_before(10 * PIECE), 0)

    def test_store_blocks_until_piece_arrives(self):
        store = MemoryPieceStore(len(DATA), PIECE)
        threading.Timer(0.05, lambda: store.put_piece(0, DATA[:PIECE])).start()
        self.assertEqual(store.read_range(0, 99, timeout=2), DATA[:100])


class TestBridgeHTTP(unittest.TestCase):
    def test_range_request_end_to_end(self):
        bridge = RangeBridge(filled_store())
        url = bridge.start()
        try:
            req = urllib.request.Request(
                url, headers={"Range": "bytes=2048-4095"})
            with urllib.request.urlopen(req, timeout=15) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(
                    r.headers["Content-Range"],
                    f"bytes 2048-4095/{len(DATA)}")
                self.assertEqual(r.read(), DATA[2048:4096])
        finally:
            bridge.stop()



class TestBridgeLifecycle(unittest.TestCase):
    def test_stop_before_start_and_repeated_stop(self):
        bridge = RangeBridge(filled_store())
        bridge.stop()  # must not wait for a serve loop that never ran
        bridge.stop()  # idempotent
        with self.assertRaises(RuntimeError):
            bridge.start()

    def test_start_stop_repeated_stop_joins_thread(self):
        bridge = RangeBridge(filled_store())
        self.assertEqual(bridge.start(), bridge.url)
        self.assertEqual(bridge.start(), bridge.url)  # idempotent
        bridge.stop()
        self.assertFalse(bridge._thread.is_alive())
        bridge.stop()  # idempotent

    def test_handler_disables_nagle(self):
        self.assertTrue(
            make_handler(filled_store()).disable_nagle_algorithm)

if __name__ == "__main__":
    unittest.main()
