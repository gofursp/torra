import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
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

from torrent_player import cli, playback
from torrent_player.adapters import libtorrent_adapter as lt_adapter
from torrent_player.adapters import mpv_adapter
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

    def test_missing_everything_raises_with_install_hint(self):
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
        # The hint must suit this OS: apt/sudo is Linux-only.
        if sys.platform.startswith("linux"):
            self.assertIn("apt install python3-libtorrent mpv", str(err))
        elif sys.platform.startswith("win"):
            self.assertNotIn("apt", str(err))
            self.assertNotIn("sudo", str(err))
            self.assertIn("pip install libtorrent", str(err))
        elif sys.platform == "darwin":
            self.assertIn("brew install libtorrent-rasterbar mpv",
                          str(err))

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
        if sys.platform.startswith("linux"):
            self.assertIn("apt install mpv", str(cm.exception))
        elif sys.platform.startswith("win"):
            self.assertNotIn("apt", str(cm.exception))
            self.assertNotIn("sudo", str(cm.exception))
            self.assertIn("mpv.io", str(cm.exception))
        elif sys.platform == "darwin":
            self.assertIn("brew install mpv", str(cm.exception))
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

    def test_windows_hint_never_suggests_apt_or_sudo(self):
        with mock.patch.object(sys, "platform", "win32"):
            err = DependencyError(["libtorrent", "mpv"])
            lt_msg = lt_adapter._missing_libtorrent_message()
            mpv_msg = mpv_adapter._missing_mpv_message()
        for message in (str(err), lt_msg, mpv_msg):
            self.assertNotIn("apt", message)
            self.assertNotIn("sudo", message)
        self.assertIn("pip install libtorrent", str(err))
        self.assertIn("pip install libtorrent", lt_msg)
        self.assertIn("mpv.io", mpv_msg)

    def test_linux_and_macos_hints(self):
        with mock.patch.object(sys, "platform", "linux"):
            self.assertIn(
                "sudo apt install python3-libtorrent mpv",
                str(DependencyError(["libtorrent", "mpv"])))
            self.assertIn("sudo apt install mpv",
                          mpv_adapter._missing_mpv_message())
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertIn(
                "brew install libtorrent-rasterbar mpv",
                str(DependencyError(["libtorrent", "mpv"])))
            self.assertIn("brew install mpv",
                          mpv_adapter._missing_mpv_message())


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

    def test_player_failure_does_not_leak_pump_thread(self):
        # Regression: the pump thread starts before the player is
        # launched, so a launch failure must release the original
        # session that owns it -- releasing a stand-in session left
        # the thread pumping a closed engine forever.
        def boom(url, extra):
            raise RuntimeError("mpv exploded")

        with self.assertRaises(RuntimeError):
            play_magnet(MAGNET, engine_factory=FakeEngine,
                        bridge_factory=FakeBridge, player=boom)
        engine = FakeEngine.instances[0]
        self.assertTrue(engine.closed)
        alive = [t for t in threading.enumerate()
                 if t.name == "torra-pump" and t.is_alive()]
        self.assertEqual(alive, [])
        calls = engine.pump_calls
        time.sleep(0.45)  # > two pump intervals (0.2s)
        self.assertEqual(engine.pump_calls, calls)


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


# ------------------------------------------------------- libtorrent adapter
def make_fake_lt(has_metadata=True):
    class FakeFile:
        offset = 0
        size = 1024

    class FakeFiles:
        def at(self, index):
            return FakeFile()

    class FakeInfo:
        def piece_length(self):
            return 256

        def num_pieces(self):
            return 4

        def files(self):
            return FakeFiles()

    class FakeHandle:
        def status(self):
            return types.SimpleNamespace(has_metadata=has_metadata)

        def torrent_file(self):
            return FakeInfo()

        def set_piece_deadline(self, piece, deadline_ms):
            pass

        def have_piece(self, piece):
            return False

        def read_piece(self, piece):
            return b""

    class FakeParams:
        save_path = None
        flags = 0

    class FakeSession:
        instances = []

        def __init__(self, settings):
            self.settings = settings
            self.params = None
            self.handle = None
            self.removed = []
            FakeSession.instances.append(self)

        def add_torrent(self, params):
            self.params = params
            self.handle = FakeHandle()
            return self.handle

        def remove_torrent(self, handle):
            self.removed.append(handle)

    fake = types.SimpleNamespace(
        session=FakeSession,
        parse_magnet_uri=lambda magnet: FakeParams(),
        torrent_flags=types.SimpleNamespace(sequential_download=1))
    return fake, FakeSession


class TestLibtorrentAdapter(unittest.TestCase):
    def test_save_path_uses_system_temp_dir(self):
        fake, sessions = make_fake_lt()
        with mock.patch.object(lt_adapter, "lt", fake):
            engine = lt_adapter.LibtorrentEngine(MAGNET)
        expected = os.path.join(tempfile.gettempdir(),
                                "torrent-player-cache")
        self.assertEqual(engine.save_path, expected)
        self.assertEqual(sessions.instances[0].params.save_path,
                         expected)
        engine.close()

    def test_metadata_wait_times_out_and_cleans_up(self):
        fake, sessions = make_fake_lt(has_metadata=False)
        with mock.patch.object(lt_adapter, "lt", fake):
            with self.assertRaises(TimeoutError):
                lt_adapter.LibtorrentEngine(
                    MAGNET, metadata_timeout=0.05)
        session = sessions.instances[0]
        self.assertEqual(session.removed, [session.handle])

    def test_close_is_idempotent_and_pump_stops(self):
        fake, sessions = make_fake_lt()
        with mock.patch.object(lt_adapter, "lt", fake):
            engine = lt_adapter.LibtorrentEngine(MAGNET)
        engine.close()
        engine.close()
        session = sessions.instances[0]
        self.assertEqual(session.removed, [session.handle])
        self.assertIsNone(engine.handle)
        self.assertIsNone(engine.session)
        engine.pump()  # no-op after close, must not raise

    def test_bad_metadata_timeout_rejected(self):
        for bad in (0, -1, "soon", True):
            with self.assertRaises(ValueError, msg=repr(bad)):
                lt_adapter.LibtorrentEngine(
                    MAGNET, metadata_timeout=bad)


# -------------------------------------------------------------------- cli
class TestCliSafePrint(unittest.TestCase):
    def test_unencodable_text_is_replaced_not_raised(self):
        class NarrowStream:
            encoding = "ascii"

            def __init__(self):
                self.buffer = io.BytesIO()

            def write(self, text):
                text.encode("ascii")  # raises like a narrow console
                self.buffer.write(text.encode("ascii"))

            def flush(self):
                pass

        stream = NarrowStream()
        cli._safe_print("Memutar: caf\u00e9 \u2014 ok", file=stream)
        self.assertEqual(stream.buffer.getvalue(),
                         b"Memutar: caf? ? ok\n")

    def test_plain_text_prints_normally(self):
        stream = io.StringIO()
        cli._safe_print("halo", file=stream)
        self.assertEqual(stream.getvalue(), "halo\n")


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
