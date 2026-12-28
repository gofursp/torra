"""Embedded-player UX: Putar plays in place, no raw stream URL in UI."""
from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request

from torrent_player.playback import play_magnet, play_stream
from torrent_player.state import DEFAULT_SETTINGS, TorraState
from torrent_player.webui import WebUIServer

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
ITEMS = [{
    "id": "tt0000001", "type": "movie", "title": "Alpha",
    "poster": "https://img.example/alpha.jpg", "year": 2024,
    "rating": 7.5, "overview": "Sinopsis.", "genres": ["Drama"],
    "imdb_id": "tt0000001",
}]


class FakeCatalog:
    last_errors = []

    def catalog(self):
        return ITEMS

    def search(self, query):
        return ITEMS

    def get(self, item_id, type=None):
        return ITEMS[0] if item_id == "tt0000001" else None

    def streams(self, type, item_id):
        return [{
            "title": "Alpha.2024.1080p", "quality": "1080p",
            "seeds": 42, "size": "1.4 GB", "addon": "Contoh",
            "stream": {"infoHash": "0123456789abcdef" * 2 + "01234567"},
        }]


def call(base, path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8")
        finally:
            e.close()


class EmbeddedPlayerPageTest(unittest.TestCase):
    def setUp(self):
        self.state = TorraState()
        self.played = []
        self.server = WebUIServer(
            FakeCatalog(), state=self.state,
            playback_fn=lambda body: self.played.append(body) or {
                "status": "playing",
                "url": "http://127.0.0.1:54321/stream"})
        self.base = self.server.start().rstrip("/")

    def tearDown(self):
        self.server.stop()

    def test_detail_has_embedded_player_and_human_status(self):
        status, body = call(self.base, "/item/tt0000001?type=movie")
        self.assertEqual(status, 200)
        self.assertIn('id="torra-video"', body)
        self.assertIn("controls", body)
        self.assertIn('id="player-wrap" hidden', body)
        self.assertIn("Menghubungkan ke peer", body)
        self.assertIn("Buffering", body)
        self.assertIn("Memutar", body)
        self.assertIn("player-fullscreen", body)
        self.assertIn("video.play()", body)  # autoplay on Putar
        self.assertNotIn("Memutar lewat", body)
        self.assertNotIn("127.0.0.1", body.split("Sumber Torrent")[1])

    def test_play_defaults_to_embedded_stream_url(self):
        self.assertEqual(DEFAULT_SETTINGS["player"], "embedded")
        status, body = call(self.base, "/api/play", "POST", {
            "stream": {"infoHash": "abc"},
            "item": {"id": "tt0000001", "type": "movie",
                     "title": "Alpha"}})
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(payload["player"], "embedded")
        self.assertEqual(payload["stream_url"],
                         "http://127.0.0.1:54321/stream")
        self.assertNotIn("url", payload)
        self.assertTrue(self.played[0]["embedded"])

    def test_mpv_is_settings_opt_in_and_hides_url(self):
        status, body = call(self.base, "/settings")
        self.assertIn('id="player-mode"', body)
        self.assertIn("Tertanam di Torra (default)", body)
        self.assertIn("mpv eksternal", body)
        call(self.base, "/api/settings", "PUT", {"player": "mpv"})
        status, body = call(self.base, "/api/play", "POST",
                            {"stream": {"infoHash": "abc"}})
        payload = json.loads(body)
        self.assertEqual(payload["player"], "mpv")
        self.assertNotIn("stream_url", payload)
        self.assertNotIn("127.0.0.1", body)
        self.assertFalse(self.played[-1]["embedded"])

    def test_progress_from_embedded_player_shape(self):
        status, body = call(self.base, "/api/progress", "POST", {
            "item_id": "tt0000001",
            "item": {"id": "tt0000001", "type": "movie",
                     "title": "Alpha", "poster": None},
            "video_id": None, "position_seconds": 120,
            "duration_seconds": 3600})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["finished"])
        status, body = call(self.base, "/api/continue")
        self.assertEqual(json.loads(body)["items"][0]["id"],
                         "tt0000001")

    def test_invalid_player_setting_rejected(self):
        with self.assertRaises(ValueError):
            self.state.update_settings({"player": "vlc"})


class EmbeddedPlaybackTest(unittest.TestCase):
    def test_embedded_magnet_launches_no_external_player(self):
        class Engine:
            store = object()

            def pump(self):
                pass

            def close(self):
                pass

        class Bridge:
            url = "http://127.0.0.1:9999/stream"

            def __init__(self, store):
                pass

            def start(self):
                return self.url

            def stop(self):
                pass

        def no_player(url, extra):
            raise AssertionError("external player must not launch")

        session = play_magnet(
            MAGNET, engine_factory=lambda m, i: Engine(),
            bridge_factory=Bridge, player=no_player, embedded=True)
        try:
            self.assertEqual(session.status, "playing")
            self.assertEqual(session.url, Bridge.url)
            self.assertIsNone(session.process)
        finally:
            session.stop()

    def test_embedded_direct_url_needs_no_mpv(self):
        session = play_stream(
            {"url": "https://cdn.example/movie.mp4"}, embedded=True)
        self.assertEqual(session.status, "playing")
        self.assertEqual(session.url, "https://cdn.example/movie.mp4")
        session.stop()


if __name__ == "__main__":
    unittest.main()
