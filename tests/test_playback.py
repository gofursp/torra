import os
import subprocess
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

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

from torrent_player import playback
from torrent_player.addons import Stream, Subtitle
from torrent_player.playback import (
    DependencyError, PlaybackSession, check_dependencies,
    play_magnet, play_stream,
)
from torrent_player.subtitles import (
    aggregate_subtitles, download_subtitle, srt_to_vtt,
)

HASH = "0123456789abcdef0123456789abcdef01234567"
MAGNET = f"magnet:?xt=urn:btih:{HASH}"


# ------------------------------------------------------------------ fakes
class FakeProc:
    """Popen-like handle; exits when wait/terminate says so."""

    def __init__(self, exit_code=0, finish_on_wait=True):
        self.exit_code = exit_code
        self.finish_on_wait = finish_on_wait
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            if self.terminated or self.finish_on_wait:
                self.returncode = self.exit_code
            else:
                raise subprocess.TimeoutExpired("mpv", timeout)
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePlayer:
    def __init__(self, proc=None):
        self.proc = proc if proc is not None else FakeProc(
            finish_on_wait=False)
        self.calls = []

    def __call__(self, url, extra):
        self.calls.append((url, list(extra)))
        return self.proc


class FakeStore:
    file_length = 1024
    piece_length = 256


class FakeEngine:
    instances = []

    def __init__(self, magnet, file_index=0):
        self.magnet = magnet
        self.file_index = file_index
        self.store = FakeStore()
        self.pump_calls = 0
        self.closed = False
        FakeEngine.instances.append(self)

    def pump(self):
        self.pump_calls += 1

    def close(self):
        self.closed = True


class FakeBridge:
    instances = []

    def __init__(self, store):
        self.store = store
        self.url = "http://127.0.0.1:54321/stream"
        self.started = False
        self.stopped = False
        FakeBridge.instances.append(self)

    def start(self):
        self.started = True
        return self.url

    def stop(self):
        self.stopped = True


def fake_pipeline(player=None):
    return dict(engine_factory=FakeEngine, bridge_factory=FakeBridge,
                player=player if player is not None else FakePlayer())


class PlaybackTestCase(unittest.TestCase):
    def setUp(self):
        FakeEngine.instances = []
        FakeBridge.instances = []


# ------------------------------------------------------------- dependencies
class TestDependencies(PlaybackTestCase):
    def test_check_dependencies_shape(self):
        deps = check_dependencies()
        self.assertEqual(set(deps), {"libtorrent", "mpv"})
        self.assertTrue(all(isinstance(v, bool) for v in deps.values()))

    def test_missing_everything_raises_with_apt_hint(self):
        with mock.patch.object(
                playback, "check_dependencies",
                return_value={"libtorrent": False, "mpv": False}):
            with self.assertRaises(DependencyError) as cm:
                play_magnet(MAGNET)
        err = cm.exception
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(err.missing, ["libtorrent", "mpv"])
        self.assertIn("libtorrent", str(err))
        self.assertIn("mpv", str(err))
        self.assertIn("apt install python3-libtorrent mpv", str(err))

    def test_partial_injection_only_checks_the_rest(self):
        # Engine+bridge injected, player not: only mpv is required,
        # and the failure happens before the engine is created.
        with mock.patch.object(
                playback, "check_dependencies",
                return_value={"libtorrent": False, "mpv": False}):
            with self.assertRaises(DependencyError) as cm:
                play_magnet(MAGNET, engine_factory=FakeEngine,
                            bridge_factory=FakeBridge)
        self.assertEqual(cm.exception.missing, ["mpv"])
        self.assertIn("apt install mpv", str(cm.exception))
        self.assertEqual(FakeEngine.instances, [])

    def test_real_environment_fallback(self):
        deps = check_dependencies()
        if all(deps.values()):
            self.skipTest("libtorrent and mpv both installed here")
        with self.assertRaises(DependencyError) as cm:
            play_magnet(MAGNET)
        self.assertEqual(
            cm.exception.missing,
            [name for name, ok in deps.items() if not ok])

    def test_bad_magnet_rejected_before_dependencies(self):
        for bad in ("", "https://example.invalid/x.torrent",
                    "magnet:?dn=no-hash", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                play_magnet(bad, **fake_pipeline())


# --------------------------------------------------------------- play_magnet
class TestPlayMagnet(PlaybackTestCase):
    def test_end_to_end_with_fakes(self):
        player = FakePlayer()
        session = play_magnet(
            MAGNET, file_index=2,
            subtitle_urls=("https://subs.example/id.srt",
                           "https://subs.example/en.srt"),
            **fake_pipeline(player))
        self.assertIsInstance(session, PlaybackSession)
        engine = FakeEngine.instances[0]
        bridge = FakeBridge.instances[0]
        self.assertEqual((engine.magnet, engine.file_index), (MAGNET, 2))
        self.assertIs(bridge.store, engine.store)
        self.assertTrue(bridge.started)
        self.assertEqual(session.url, bridge.url)
        self.assertEqual(session.status, "playing")
        self.assertEqual(player.calls, [(
            bridge.url,
            ["--sub-file=https://subs.example/id.srt",
             "--sub-file=https://subs.example/en.srt"])])
        self.assertGreaterEqual(engine.pump_calls, 1)

        session.stop()
        self.assertEqual(session.status, "stopped")
        self.assertTrue(player.proc.terminated)
        self.assertTrue(bridge.stopped)
        self.assertTrue(engine.closed)
        session.stop()  # idempotent
        self.assertEqual(session.status, "stopped")

    def test_player_object_with_play_method(self):
        class PlayerObj:
            def __init__(self):
                self.calls = []
                self.proc = FakeProc(finish_on_wait=False)

            def play(self, url, extra):
                self.calls.append((url, extra))
                return self.proc

        player = PlayerObj()
        session = play_magnet(MAGNET, **fake_pipeline(player))
        self.assertEqual(player.calls[0][1], [])
        session.stop()

    def test_wait_true_blocks_and_releases(self):
        player = FakePlayer(FakeProc(exit_code=0, finish_on_wait=True))
        session = play_magnet(MAGNET, wait=True, **fake_pipeline(player))
        self.assertEqual(session.status, "finished")
        self.assertTrue(FakeBridge.instances[0].stopped)
        self.assertTrue(FakeEngine.instances[0].closed)
        self.assertFalse(player.proc.terminated)

    def test_player_failure_releases_bridge_and_engine(self):
        def boom(url, extra):
            raise RuntimeError("mpv exploded")

        with self.assertRaises(RuntimeError):
            play_magnet(MAGNET, engine_factory=FakeEngine,
                        bridge_factory=FakeBridge, player=boom)
        self.assertTrue(FakeBridge.instances[0].stopped)
        self.assertTrue(FakeEngine.instances[0].closed)


# ------------------------------------------------------------ session wait
class TestSessionWait(PlaybackTestCase):
    def test_wait_timeout_returns_none_and_keeps_playing(self):
        player = FakePlayer(FakeProc(finish_on_wait=False))
        session = play_magnet(MAGNET, **fake_pipeline(player))
        self.assertIsNone(session.wait(timeout=0.01))
        self.assertEqual(session.status, "playing")
        self.assertFalse(FakeBridge.instances[0].stopped)
        # Player then exits; a second wait collects it.
        player.proc.returncode = 3
        self.assertEqual(session.wait(timeout=1), 3)
        self.assertEqual(session.status, "finished")
        self.assertTrue(FakeBridge.instances[0].stopped)
        session.stop()  # CLI finally-stop after wait: harmless
        self.assertEqual(session.status, "finished")

    def test_wait_external_returns_immediately(self):
        session = play_stream({"externalUrl": "https://example.invalid/x"})
        self.assertIsNone(session.wait())
        self.assertIsNone(session.wait(timeout=5))
        self.assertEqual(session.status, "external")


# --------------------------------------------------------------- play_stream
class TestPlayStream(PlaybackTestCase):
    def test_info_hash_dict_builds_magnet_with_trackers(self):
        player = FakePlayer()
        session = play_stream(
            {"infoHash": HASH.upper(), "fileIdx": 1,
             "sources": ["tracker:udp://tracker.example:1337/announce",
                         "dht:" + HASH],
             "subtitles": [{"id": "s1", "url": "https://s.example/a.srt",
                            "lang": "ind"}]},
            subtitle_urls=("https://s.example/first.srt",),
            **fake_pipeline(player))
        engine = FakeEngine.instances[0]
        self.assertTrue(engine.magnet.startswith(
            f"magnet:?xt=urn:btih:{HASH}"))
        self.assertIn("tr=udp%3A%2F%2Ftracker.example%3A1337%2Fannounce",
                      engine.magnet)
        self.assertEqual(engine.file_index, 1)
        self.assertEqual(player.calls[0][1], [
            "--sub-file=https://s.example/first.srt",
            "--sub-file=https://s.example/a.srt"])
        session.stop()

    def test_stream_object_torrent_uses_magnet_uri(self):
        player = FakePlayer()
        stream = Stream(info_hash=HASH, file_idx=0,
                        subtitles=[Subtitle(id="x", lang="eng",
                                            url="https://s.example/e.srt")])
        session = play_stream(stream, **fake_pipeline(player))
        self.assertEqual(FakeEngine.instances[0].magnet,
                         f"magnet:?xt=urn:btih:{HASH}")
        self.assertEqual(player.calls[0][1],
                         ["--sub-file=https://s.example/e.srt"])
        session.stop()

    def test_url_goes_straight_to_player(self):
        player = FakePlayer()

        def no_engine(magnet, file_index=0):
            raise AssertionError("engine must not be created for url")

        session = play_stream(
            {"url": "https://cdn.example/movie.mp4"},
            engine_factory=no_engine, player=player)
        self.assertEqual(session.url, "https://cdn.example/movie.mp4")
        self.assertEqual(session.status, "playing")
        self.assertEqual(player.calls,
                         [("https://cdn.example/movie.mp4", [])])
        session.stop()
        self.assertTrue(player.proc.terminated)

    def test_url_without_mpv_raises_dependency_error(self):
        with mock.patch.object(
                playback, "check_dependencies",
                return_value={"libtorrent": True, "mpv": False}):
            with self.assertRaises(DependencyError) as cm:
                play_stream({"url": "https://cdn.example/movie.mp4"})
        self.assertEqual(cm.exception.missing, ["mpv"])

    def test_external_and_youtube_launch_nothing(self):
        def no_player(url, extra):
            raise AssertionError("player must not be called")

        session = play_stream(
            {"externalUrl": "https://example.invalid/watch"},
            player=no_player)
        self.assertEqual(session.status, "external")
        self.assertEqual(session.url, "https://example.invalid/watch")
        session.stop()
        self.assertEqual(session.status, "stopped")

        session = play_stream(Stream(yt_id="dQw4w9WgXcQ"),
                              player=no_player)
        self.assertEqual(session.status, "external")
        self.assertEqual(
            session.url,
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_invalid_streams_rejected(self):
        player = FakePlayer()
        for bad in ({}, {"name": "no source"},
                    {"url": "file:///etc/passwd"},
                    {"externalUrl": "javascript:alert(1)"},
                    {"ytId": "bad id/with slashes"}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                play_stream(bad, player=player)
        self.assertEqual(player.calls, [])


# ---------------------------------------------------------------- subtitles
class FakeSubtitleClient:
    def __init__(self, items=None, error=None):
        self.items = items or []
        self.error = error
        self.calls = []

    def subtitles(self, type, id, extra=None):
        self.calls.append((type, id, extra))
        if self.error is not None:
            raise self.error
        return self.items


class TestAggregateSubtitles(unittest.TestCase):
    def test_merge_dedupe_order_and_skip_failures(self):
        a = FakeSubtitleClient([
            Subtitle(id="1", url="https://s.example/en.srt", lang="eng"),
            Subtitle(id="2", url="https://s.example/id.srt", lang="ind"),
            {"id": "3", "url": "https://s.example/es.srt", "lang": "spa"},
        ])
        broken = FakeSubtitleClient(error=RuntimeError("addon down"))
        b = FakeSubtitleClient([
            {"id": "dup", "url": "https://s.example/id.srt",
             "lang": "ind"},
            {"id": "4", "url": "https://s.example/id2.srt", "lang": "ind"},
            {"id": "bad", "url": "", "lang": "eng"},
        ])
        result = aggregate_subtitles(
            [a, broken, b], "movie", "tt0063350",
            langs=["id", "en"], extra={"videoHash": "abc"})
        self.assertEqual([d["url"] for d in result], [
            "https://s.example/id.srt",    # ind first (pref "id")
            "https://s.example/id2.srt",
            "https://s.example/en.srt",    # eng second (pref "en")
            "https://s.example/es.srt",    # unpreferred last
        ])
        self.assertEqual(result[0]["id"], "2")  # first dup wins
        self.assertEqual(a.calls,
                         [("movie", "tt0063350", {"videoHash": "abc"})])
        self.assertEqual(broken.calls[0][:2], ("movie", "tt0063350"))

    def test_no_lang_preference_keeps_addon_order(self):
        client = FakeSubtitleClient([
            {"id": "1", "url": "https://s.example/z.srt", "lang": "spa"},
            {"id": "2", "url": "https://s.example/a.srt", "lang": "ind"},
        ])
        result = aggregate_subtitles([client], "movie", "tt1")
        self.assertEqual([d["lang"] for d in result], ["spa", "ind"])
        self.assertEqual(aggregate_subtitles([], "movie", "tt1"), [])


class TestSrtToVtt(unittest.TestCase):
    def test_conversion(self):
        srt = ("\ufeff1\r\n"
               "00:00:01,000 --> 00:00:04,500\r\n"
               "{\\an8}Halo, dunia!\r\n"
               "Baris kedua.\r\n"
               "\r\n"
               "2\r\n"
               "01:02:03,25 --> 01:02:05,000 X1:10 X2:600\r\n"
               "<i>Miring</i>\r\n")
        self.assertEqual(
            srt_to_vtt(srt),
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:04.500\n"
            "Halo, dunia!\n"
            "Baris kedua.\n\n"
            "01:02:03.250 --> 01:02:05.000 X1:10 X2:600\n"
            "<i>Miring</i>\n")

    def test_short_timestamps_and_junk_blocks(self):
        srt = ("bukan cue sama sekali\n\n"
               "1\n00:01,500 --> 00:03,000\nSingkat.\n")
        self.assertEqual(
            srt_to_vtt(srt),
            "WEBVTT\n\n00:00:01.500 --> 00:00:03.000\nSingkat.\n")

    def test_already_vtt_and_empty(self):
        vtt = "WEBVTT\r\n\r\n00:00:01.000 --> 00:00:02.000\r\nHi\r\n"
        self.assertEqual(
            srt_to_vtt(vtt),
            "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n")
        self.assertEqual(srt_to_vtt(""), "WEBVTT\n")
        self.assertEqual(srt_to_vtt("  \n\n"), "WEBVTT\n")


class TestDownloadSubtitle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        body = b"1\n00:00:01,000 --> 00:00:02,000\nHalo\n"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/sub.srt":
                    payload = body
                elif self.path == "/big.srt":
                    payload = b"x" * 100_000
                elif self.path == "/redir-file":
                    self.send_response(302)
                    self.send_header("Location", "file:///etc/passwd")
                    self.end_headers()
                    return
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.body = body

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_loopback_bypasses_env_proxy(self):
        env = {"http_proxy": "http://127.0.0.1:9",
               "https_proxy": "http://127.0.0.1:9",
               "NO_PROXY": "", "no_proxy": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(
                download_subtitle(self.base + "/sub.srt"), self.body)

    def test_download_ok(self):
        self.assertEqual(download_subtitle(self.base + "/sub.srt"),
                         self.body)

    def test_size_cap(self):
        with self.assertRaises(ValueError):
            download_subtitle(self.base + "/big.srt", max_bytes=1024)

    def test_scheme_validation_before_network(self):
        for bad in ("file:///etc/passwd", "ftp://example.invalid/x.srt",
                    "example.invalid/x.srt", "https://", "", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                download_subtitle(bad)

    def test_http_error_and_bad_redirect(self):
        with self.assertRaises(urllib.error.HTTPError):
            download_subtitle(self.base + "/missing.srt")
        with self.assertRaises(urllib.error.URLError):
            download_subtitle(self.base + "/redir-file")


if __name__ == "__main__":
    unittest.main()
