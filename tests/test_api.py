import os
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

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

from torrent_player.catalog import CatalogService, InMemoryCatalogSource
from torrent_player.webui import WebUIServer


class FakeState:
    """TorraState spec double (real one covered by test_state.py)."""

    def __init__(self):
        self._settings = {"subtitle_langs": ["ind", "eng"],
                          "buffer_seconds": 60, "hwdec": True}
        self._addons = []
        self._users = {}
        self._tokens = {}

    @property
    def settings(self):
        return dict(self._settings)

    def update_settings(self, values):
        for key in values:
            if key not in self._settings:
                raise ValueError(f"unknown setting {key}")
        self._settings.update(values)
        return self.settings

    def addons(self):
        return list(self._addons)

    def install_addon(self, url, client_factory=None):
        manifest = client_factory(url).manifest()
        addon = {"id": manifest.id, "name": manifest.name,
                 "version": manifest.version, "url": url}
        self._addons = [a for a in self._addons
                        if a["id"] != addon["id"]] + [addon]
        return addon

    def remove_addon(self, id_or_url):
        before = len(self._addons)
        self._addons = [a for a in self._addons
                        if id_or_url not in (a["id"], a["url"])]
        return len(self._addons) != before

    def has_users(self):
        return bool(self._users)

    def register(self, username, password):
        if username in self._users or not password:
            raise ValueError("bad registration")
        self._users[username] = password
        return {"username": username}

    def login(self, username, password):
        if self._users.get(username) != password:
            raise ValueError("bad credentials")
        token = f"tok-{username}"
        self._tokens[token] = username
        return token

    def logout(self, token):
        self._tokens.pop(token, None)

    def user_for_token(self, token):
        user = self._tokens.get(token)
        return {"username": user} if user else None

    def export_bundle(self):
        return {"settings": self.settings, "addons": self.addons()}

    def import_bundle(self, bundle):
        self._settings.update(bundle.get("settings") or {})
        self._addons = list(bundle.get("addons") or [])


class FakeAddonClient:
    def __init__(self, url):
        self.url = url

    def manifest(self):
        return SimpleNamespace(id="org.example.subs", name="Subs",
                               version="1.0.0")

    def subtitles(self, type, id, extra=None):
        from torrent_player.addons import Subtitle
        return [Subtitle(id="s1", lang="eng",
                         url="https://x/en.srt"),
                Subtitle(id="s2", lang="ind",
                         url="https://x/id.srt")]


ITEMS = [
    {"id": "alpha", "type": "movie", "name": "Alpha", "year": 2020},
    {"id": "beta", "type": "movie", "name": "Beta", "year": 2021},
]


def call(base, path, method="GET", body=None, token=None):
    data = (json.dumps(body).encode("utf-8")
            if body is not None else None)
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type":
                                          "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        finally:
            e.close()


class ApiWriteTest(unittest.TestCase):
    def setUp(self):
        self.state = FakeState()
        self.service = CatalogService(
            sources=[InMemoryCatalogSource(ITEMS)])
        self.server = WebUIServer(
            self.service, state=self.state,
            playback_fn=lambda body: {"status": "playing",
                                      "url": "http://127.0.0.1/stream"},
            addon_client_factory=FakeAddonClient)
        self.base = self.server.start().rstrip("/")

    def tearDown(self):
        self.server.stop()

    def test_library_add_remove_server_side(self):
        status, payload = call(self.base, "/api/library", "POST",
                               {"item_id": "alpha", "favorite": True})
        self.assertEqual(status, 201)
        self.assertTrue(self.service.library.is_favorite("alpha"))
        status, payload = call(self.base, "/api/library")
        self.assertEqual([i["id"] for i in payload["items"]], ["alpha"])
        status, _ = call(self.base, "/api/library/alpha", "DELETE")
        self.assertEqual(status, 200)
        status, payload = call(self.base, "/api/library")
        self.assertEqual(payload["items"], [])
        status, _ = call(self.base, "/api/library/alpha", "DELETE")
        self.assertEqual(status, 404)

    def test_progress_continue_watching(self):
        status, payload = call(
            self.base, "/api/progress", "POST",
            {"item_id": "beta", "position_seconds": 300,
             "duration_seconds": 1000})
        self.assertEqual(status, 200)
        self.assertFalse(payload["finished"])
        status, payload = call(self.base, "/api/continue")
        self.assertEqual(payload["items"][0]["id"], "beta")
        self.assertAlmostEqual(payload["items"][0]["progress"], 0.3)
        # >95% finishes and leaves continue-watching.
        call(self.base, "/api/progress", "POST",
             {"item_id": "beta", "position_seconds": 990,
              "duration_seconds": 1000})
        status, payload = call(self.base, "/api/continue")
        self.assertEqual(payload["items"], [])

    def test_settings_and_addon_management(self):
        status, payload = call(self.base, "/api/settings", "PUT",
                               {"buffer_seconds": 120})
        self.assertEqual(payload["settings"]["buffer_seconds"], 120)
        status, _ = call(self.base, "/api/settings", "PUT",
                         {"nope": 1})
        self.assertEqual(status, 400)
        status, payload = call(
            self.base, "/api/addons", "POST",
            {"url": "https://addon.example/manifest.json"})
        self.assertEqual(status, 201)
        self.assertEqual(payload["addon"]["id"], "org.example.subs")
        status, payload = call(self.base, "/api/addons")
        self.assertEqual(payload["count"], 1)
        # Subtitles aggregate from installed addon, ind first.
        status, payload = call(self.base, "/api/subtitles/movie/alpha")
        self.assertEqual([s["lang"] for s in payload["subtitles"]],
                         ["ind", "eng"])
        status, _ = call(self.base, "/api/addons/org.example.subs",
                         "DELETE")
        self.assertEqual(status, 200)

    def test_auth_required_once_account_exists(self):
        call(self.base, "/api/auth/register", "POST",
             {"username": "gofur", "password": "secret1"})
        status, _ = call(self.base, "/api/library", "POST",
                         {"item_id": "alpha"})
        self.assertEqual(status, 401)
        status, payload = call(self.base, "/api/auth/login", "POST",
                               {"username": "gofur",
                                "password": "secret1"})
        token = payload["token"]
        status, _ = call(self.base, "/api/library", "POST",
                         {"item_id": "alpha"}, token=token)
        self.assertEqual(status, 201)
        status, payload = call(self.base, "/api/auth/me", token=token)
        self.assertEqual(payload["user"]["username"], "gofur")
        call(self.base, "/api/auth/logout", "POST", {}, token=token)
        status, payload = call(self.base, "/api/auth/me", token=token)
        self.assertIsNone(payload["user"])

    def test_play_and_sync(self):
        status, payload = call(self.base, "/api/play", "POST",
                               {"magnet": "magnet:?xt=urn:btih:abc"})
        self.assertEqual(payload["status"], "playing")
        status, payload = call(self.base, "/api/sync")
        self.assertIn("settings", payload["bundle"])
        status, payload = call(
            self.base, "/api/sync", "POST",
            {"settings": {"buffer_seconds": 90}, "addons": []})
        self.assertEqual(payload["bundle"]["settings"]
                         ["buffer_seconds"], 90)

    def test_settings_page_renders(self):
        with urllib.request.urlopen(self.base + "/settings",
                                    timeout=15) as r:
            body = r.read().decode("utf-8")
        self.assertIn("Pengaturan", body)
        self.assertIn("Pasang Addon", body)


if __name__ == "__main__":
    unittest.main()
