import os
import json
import sys
import unittest
import urllib.error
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

from torrent_player.webui import WebUIServer, make_handler

ITEM_KEYS = {
    "id", "title", "type", "year", "poster", "overview", "genres",
    "rating", "runtime", "stream_url", "in_library", "progress",
}


def fetch(url, method="GET"):
    """Return (status, headers, body-text); HTTP errors are results."""
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.headers, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.headers, e.read().decode("utf-8")
        finally:
            e.close()


class FakeCatalog:
    """Full catalog interface, to prove dependency injection is used."""

    ITEMS = [
        {"id": "alpha", "title": "Alpha Movie", "type": "movie",
         "year": 2020, "genres": ["Drama"], "rating": 8.1,
         "overview": "Film pertama.", "in_library": True,
         "progress": 0.5},
        {"id": "beta", "title": "Beta Series", "type": "series",
         "year": 2023, "genres": ["Sci-Fi"], "rating": 7.2,
         "overview": "Serial kedua."},
        {"id": "evil", "title": "<script>alert(1)</script>",
         "type": "movie", "year": 2024, "overview": "Judul jahat."},
    ]

    def catalog(self):
        return list(self.ITEMS)

    def search(self, query):
        q = query.lower()
        return [i for i in self.ITEMS if q in i["title"].lower()]

    def library(self):
        return [self.ITEMS[0]]

    def continue_watching(self):
        return [self.ITEMS[0]]

    def get(self, item_id):
        for item in self.ITEMS:
            if item["id"] == item_id:
                return item
        return None


class TestWebUI(unittest.TestCase):
    def setUp(self):
        self.server = WebUIServer(
            catalog=FakeCatalog(),
            stream_resolver=lambda item_id:
                f"http://127.0.0.1:9999/stream/{item_id}")
        self.base = self.server.start().rstrip("/")
        self.addCleanup(self.server.stop)

    def get(self, path):
        return fetch(self.base + path)

    def get_json(self, path):
        status, headers, body = self.get(path)
        self.assertEqual(status, 200, path)
        self.assertIn("application/json", headers["Content-Type"])
        return json.loads(body)

    # -- pages ------------------------------------------------------
    def test_home_page(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn("Torra", body)
        self.assertIn("Alpha Movie", body)
        self.assertIn('id="search-input"', body)
        self.assertIn('id="catalog-grid"', body)
        self.assertIn('href="/item/alpha?type=movie"', body)
        # inline assets only: no framework / CDN
        self.assertNotIn("<script src", body)
        self.assertNotIn("cdn", body.lower())

    def test_home_escapes_catalog_html(self):
        _, _, body = self.get("/")
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)

    def test_detail_page(self):
        status, _, body = self.get("/item/alpha")
        self.assertEqual(status, 200)
        self.assertIn("Torra", body)
        self.assertIn("Alpha Movie", body)
        self.assertIn("Film pertama.", body)
        self.assertIn("Sumber Torrent", body)

    def test_player_page_uses_injected_stream_url(self):
        status, _, body = self.get("/watch/alpha")
        self.assertEqual(status, 200)
        self.assertIn("<video", body)
        self.assertIn("controls", body)
        self.assertIn('src="http://127.0.0.1:9999/stream/alpha"', body)

    def test_library_and_continue_pages(self):
        for path in ("/library", "/continue"):
            status, _, body = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertIn("Alpha Movie", body)

    def test_head_request(self):
        status, _, body = fetch(self.base + "/", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(body, "")

    # -- API --------------------------------------------------------
    def test_api_catalog_shape(self):
        data = self.get_json("/api/catalog")
        self.assertEqual(data["count"], len(data["items"]))
        self.assertEqual(data["count"], 3)
        for item in data["items"]:
            self.assertTrue(ITEM_KEYS <= set(item), item)
        alpha = data["items"][0]
        self.assertEqual(alpha["id"], "alpha")
        self.assertEqual(alpha["genres"], ["Drama"])
        self.assertEqual(alpha["progress"], 0.5)

    def test_api_search(self):
        data = self.get_json("/api/search?q=beta")
        self.assertEqual(data["query"], "beta")
        self.assertEqual([i["id"] for i in data["items"]], ["beta"])
        self.assertEqual(data["count"], 1)

        data = self.get_json("/api/search?q=tidak-ada")
        self.assertEqual(data["items"], [])
        self.assertEqual(data["count"], 0)

        data = self.get_json("/api/search")
        self.assertEqual(data["count"], 3)

    def test_api_library_and_continue(self):
        library = self.get_json("/api/library")
        self.assertEqual([i["id"] for i in library["items"]], ["alpha"])
        self.assertEqual(library["count"], 1)

        cont = self.get_json("/api/continue")
        self.assertEqual([i["id"] for i in cont["items"]], ["alpha"])
        self.assertEqual(cont["items"][0]["progress"], 0.5)

    # -- 404 --------------------------------------------------------
    def test_404_page(self):
        status, _, body = self.get("/halaman-tidak-ada")
        self.assertEqual(status, 404)
        self.assertIn("Torra", body)

    def test_404_unknown_item_and_watch(self):
        self.assertEqual(self.get("/item/nope")[0], 404)
        self.assertEqual(self.get("/watch/nope")[0], 404)

    def test_404_api_is_json(self):
        status, headers, body = self.get("/api/tidak-ada")
        self.assertEqual(status, 404)
        self.assertIn("application/json", headers["Content-Type"])
        self.assertEqual(json.loads(body), {"error": "not found"})


class TestWebUIDefaultsAndFallbacks(unittest.TestCase):
    def test_default_sample_catalog(self):
        with WebUIServer() as server:
            base = server.url.rstrip("/")
            status, _, body = fetch(base + "/")
            self.assertEqual(status, 200)
            self.assertIn("Torra", body)

            status, _, body = fetch(base + "/api/catalog")
            data = json.loads(body)
            self.assertGreaterEqual(data["count"], 3)
            self.assertTrue(
                all(ITEM_KEYS <= set(i) for i in data["items"]))

            # sample data feeds library + continue out of the box
            _, _, body = fetch(base + "/api/library")
            self.assertGreater(json.loads(body)["count"], 0)
            _, _, body = fetch(base + "/api/continue")
            cont = json.loads(body)
            self.assertGreater(cont["count"], 0)
            self.assertTrue(
                all(0 < i["progress"] < 1 for i in cont["items"]))

    def test_plain_list_catalog_fallbacks(self):
        """A bare list works: search/library/continue/get derived."""
        items = [
            {"id": "one", "title": "Satu", "in_library": True,
             "progress": 25},  # percent tolerated -> 0.25
            {"id": "two", "title": "Dua"},
        ]
        with WebUIServer(catalog=items,
                         stream_url="http://127.0.0.1:8888/{id}") as s:
            base = s.url.rstrip("/")
            _, _, body = fetch(base + "/api/search?q=satu")
            self.assertEqual(
                [i["id"] for i in json.loads(body)["items"]], ["one"])
            _, _, body = fetch(base + "/api/library")
            self.assertEqual(
                [i["id"] for i in json.loads(body)["items"]], ["one"])
            _, _, body = fetch(base + "/api/continue")
            cont = json.loads(body)["items"]
            self.assertEqual(cont[0]["progress"], 0.25)
            status, _, body = fetch(base + "/watch/two")
            self.assertEqual(status, 200)
            self.assertIn('src="http://127.0.0.1:8888/two"', body)

    def test_range_bridge_object_as_stream_source(self):
        class FakeBridge:
            url = "http://127.0.0.1:7777/stream"

        with WebUIServer(catalog=[{"id": "x", "title": "X"}],
                         range_bridge=FakeBridge()) as s:
            status, _, body = fetch(s.url.rstrip("/") + "/watch/x")
            self.assertEqual(status, 200)
            self.assertIn('src="http://127.0.0.1:7777/stream"', body)

    def test_catalog_service_shape(self):
        """browse() + library/continue section objects with entries
        wrapping items (the torrent_player.catalog shapes)."""
        from types import SimpleNamespace as NS

        alpha = NS(id="alpha", type="movie", name="Alpha",
                   poster=None, year=2020, genres=("Drama",))
        beta = NS(id="beta", type="series", name="Beta",
                  poster=None, year=2023, genres=())

        class Service:
            def browse(self):
                return [alpha, beta]

            def search(self, query):
                if not query:
                    return []  # service semantics; UI normalizes
                return [i for i in (alpha, beta)
                        if query.lower() in i.name.lower()]

            library = NS(entries=lambda: [
                NS(item=alpha, watchlist=True, favorite=False)])
            continue_watching = NS(entries=lambda: [
                NS(item=beta, position_seconds=300.0,
                   duration_seconds=1200.0, progress=0.25)])

        with WebUIServer(catalog=Service()) as s:
            base = s.url.rstrip("/")
            _, _, body = fetch(base + "/api/catalog")
            data = json.loads(body)
            self.assertEqual([i["title"] for i in data["items"]],
                             ["Alpha", "Beta"])
            _, _, body = fetch(base + "/api/search")
            self.assertEqual(json.loads(body)["count"], 2)
            _, _, body = fetch(base + "/api/library")
            library = json.loads(body)["items"]
            self.assertEqual([i["id"] for i in library], ["alpha"])
            self.assertTrue(library[0]["in_library"])
            _, _, body = fetch(base + "/api/continue")
            cont = json.loads(body)["items"]
            self.assertEqual([i["id"] for i in cont], ["beta"])
            self.assertEqual(cont[0]["progress"], 0.25)
            status, _, body = fetch(base + "/item/beta")
            self.assertEqual(status, 200)
            self.assertIn("Beta", body)

    def test_player_without_stream_says_so(self):
        with WebUIServer(catalog=[{"id": "x", "title": "X"}]) as s:
            status, _, body = fetch(s.url.rstrip("/") + "/watch/x")
            self.assertEqual(status, 200)
            self.assertIn("<video", body)
            self.assertIn("Stream belum tersedia", body)



class TestWebUIServerLifecycle(unittest.TestCase):
    def test_stop_before_start_and_repeated_stop(self):
        server = WebUIServer(catalog=[])
        server.stop()  # must not wait for a serve loop that never ran
        server.stop()  # idempotent
        with self.assertRaises(RuntimeError):
            server.start()

    def test_start_stop_repeated_stop_joins_thread(self):
        server = WebUIServer(catalog=[])
        self.assertEqual(server.start(), server.url)
        self.assertEqual(server.start(), server.url)  # idempotent
        server.stop()
        self.assertFalse(server._thread.is_alive())
        server.stop()  # idempotent

    def test_handler_disables_nagle(self):
        self.assertTrue(make_handler([]).disable_nagle_algorithm)

if __name__ == "__main__":
    unittest.main()
