import os
import json
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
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

from torrent_player.addons import (
    AddonClient, AddonConnectionError, AddonHTTPError,
    AddonProtocolError, AddonRouter, AddonServer, AddonTimeoutError,
    Catalog, Manifest, Meta, Resource, Stream, Subtitle, make_handler,
)
from torrent_player.example_addon import FILMS, ID_PREFIX, build_router

HASH = "0123456789abcdef0123456789abcdef01234567"


class TestModels(unittest.TestCase):
    def test_manifest_roundtrip_and_supports(self):
        m = Manifest.from_dict({
            "id": "org.example.x", "version": "1.0.0", "name": "X",
            "resources": ["catalog",
                          {"name": "stream", "types": ["movie"],
                           "idPrefixes": ["tt"]}],
            "types": ["movie"],
            "catalogs": [{"type": "movie", "id": "top", "name": "Top",
                          "extra": [{"name": "search"}],
                          "extraSupported": ["skip"]}],
            "futureField": {"kept": True},
        })
        self.assertEqual(m.resource_names, ["catalog", "stream"])
        self.assertTrue(m.supports("catalog", "movie"))
        self.assertTrue(m.supports("stream", "movie", "tt0063350"))
        self.assertFalse(m.supports("stream", "series", "tt0063350"))
        self.assertFalse(m.supports("stream", "movie", "xx1"))
        self.assertFalse(m.supports("meta", "movie", "tt0063350"))
        self.assertEqual(m.catalog("movie", "top").extra_names,
                         ["search", "skip"])
        again = Manifest.from_dict(m.to_dict())
        self.assertEqual(again.to_dict(), m.to_dict())
        self.assertEqual(again.unknown["futureField"], {"kept": True})
        # Unscoped resource serializes back as a plain string.
        self.assertEqual(m.to_dict()["resources"][0], "catalog")

    def test_manifest_validation(self):
        for bad in ({}, {"id": "x"}, {"id": "x", "version": "1"},
                    {"id": "", "version": "1", "name": "X"},
                    {"id": "x", "version": "1", "name": "X",
                     "resources": "stream"},
                    {"id": "x", "version": "1", "name": "X",
                     "catalogs": [{"type": "movie"}]},
                    "not-a-dict"):
            with self.assertRaises(AddonProtocolError, msg=repr(bad)):
                Manifest.from_dict(bad)

    def test_meta_roundtrip_and_coercion(self):
        meta = Meta.from_dict({
            "id": "tt0903747", "type": "series", "name": "Show",
            "year": 2008, "imdbRating": "9.5", "genres": ["Drama"],
            "videos": [{"id": "tt0903747:1:1", "title": "Pilot",
                        "season": 1, "episode": 1}],
        })
        self.assertEqual(meta.release_info, "2008")
        self.assertEqual(meta.imdb_rating, 9.5)
        self.assertEqual(meta.videos[0].episode, 1)
        self.assertEqual(Meta.from_dict(meta.to_dict()).to_dict(),
                         meta.to_dict())
        with self.assertRaises(AddonProtocolError):
            Meta.from_dict({"id": "x", "type": "movie"})  # no name
        with self.assertRaises(AddonProtocolError):
            Meta.from_dict({"id": "x", "type": "movie", "name": "X",
                            "genres": "Drama"})

    def test_stream_validation_and_magnet(self):
        s = Stream.from_dict({
            "name": "1080p", "infoHash": HASH, "fileIdx": 2,
            "sources": ["tracker:udp://tracker.example:1337/announce",
                        "dht:" + HASH]})
        self.assertEqual(s.kind, "torrent")
        self.assertTrue(s.magnet_uri.startswith(
            f"magnet:?xt=urn:btih:{HASH}&tr=udp%3A%2F%2F"))
        self.assertEqual(Stream(url="https://example.invalid/v.mp4").kind,
                         "url")
        for bad in ({}, {"name": "no source"},
                    {"infoHash": "xyz"},
                    {"infoHash": HASH, "fileIdx": -1},
                    {"infoHash": HASH, "fileIdx": True}):
            with self.assertRaises(AddonProtocolError, msg=repr(bad)):
                Stream.from_dict(bad)

    def test_subtitle_and_catalog_models(self):
        sub = Subtitle.from_dict(
            {"id": "1", "url": "https://example.invalid/en.srt",
             "lang": "eng"})
        self.assertEqual(sub.to_dict()["lang"], "eng")
        with self.assertRaises(AddonProtocolError):
            Subtitle.from_dict({"id": "1", "lang": "eng"})  # no url
        cat = Catalog(type="movie", id="top", name="Top",
                      extra=[{"name": "genre", "options": ["Horror"]}])
        self.assertEqual(cat.extra[0].options, ["Horror"])
        self.assertEqual(
            Resource.from_dict("meta").to_dict(), "meta")


class TestRouterPure(unittest.TestCase):
    def setUp(self):
        self.router = build_router()

    def test_manifest_route(self):
        status, body = self.router.handle("GET", "/manifest.json")
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], "org.torra.example.public-domain")
        self.assertEqual(body["catalogs"][0]["id"], "public-domain")

    def test_catalog_extra_parsing(self):
        status, body = self.router.handle(
            "GET", "/catalog/movie/public-domain/"
                   "search=night%20of&skip=0.json")
        self.assertEqual(status, 200)
        self.assertEqual([m["name"] for m in body["metas"]],
                         ["Night of the Living Dead"])
        status, body = self.router.handle(
            "GET", "/catalog/movie/public-domain/genre=Comedy.json")
        self.assertEqual({m["name"] for m in body["metas"]},
                         {"Charade", "His Girl Friday"})

    def test_unknown_routes_and_method(self):
        for method, path, want in [
                ("GET", "/nope.json", 404),
                ("GET", "/catalog/movie/unknown.json", 404),
                ("GET", "/meta/movie/torra-pd:nope-1900.json", 404),
                ("GET", "/stream/movie", 404),          # missing .json
                ("POST", "/manifest.json", 405),
                ("DELETE", "/catalog/movie/public-domain.json", 405)]:
            status, body = self.router.handle(method, path)
            self.assertEqual(status, want, f"{method} {path}")
            self.assertIn("error", body)

    def test_unserved_stream_resource_is_empty_not_error(self):
        router = AddonRouter(Manifest(id="x", version="1", name="X"))
        status, body = router.handle("GET", "/stream/movie/tt1.json")
        self.assertEqual((status, body), (200, {"streams": []}))
        status, _ = router.handle("GET", "/meta/movie/tt1.json")
        self.assertEqual(status, 404)

    def test_handler_exception_is_500_without_leak(self):
        router = AddonRouter(Manifest(id="x", version="1", name="X"))

        @router.stream()
        def boom(type, id):
            raise RuntimeError("secret internals")

        status, body = router.handle("GET", "/stream/movie/tt1.json")
        self.assertEqual(status, 500)
        self.assertNotIn("secret", json.dumps(body))

    def test_wrapper_passthrough_for_cache_hints(self):
        router = AddonRouter(Manifest(id="x", version="1", name="X"))

        @router.catalog("movie", "top")
        def top(extra):
            return {"metas": [], "cacheMaxAge": 3600}

        status, body = router.handle("GET", "/catalog/movie/top.json")
        self.assertEqual(body["cacheMaxAge"], 3600)


class ExampleAddonServerCase(unittest.TestCase):
    """Client against the example addon served in-process."""

    @classmethod
    def setUpClass(cls):
        cls.server = AddonServer(build_router())
        cls.base = cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def client(self, **kw):
        return AddonClient(self.base, timeout=15, **kw)

    def test_manifest_via_base_and_manifest_url(self):
        for url in (self.base, self.base + "/",
                    self.server.manifest_url):
            manifest = AddonClient(url, timeout=15).manifest()
            self.assertEqual(manifest.name,
                             "Torra Public Domain Films (example)")
            self.assertTrue(manifest.supports(
                "stream", "movie", ID_PREFIX + "nosferatu-1922"))
            self.assertFalse(manifest.supports(
                "stream", "movie", "tt0063350"))
        self.assertTrue(self.client().transport_url.startswith(
            "torra://127.0.0.1:"))

    def test_catalog_search_genre_skip(self):
        client = self.client()
        all_films = client.catalog("movie", "public-domain")
        self.assertEqual(len(all_films), len(FILMS))
        self.assertTrue(all(isinstance(f, Meta) for f in all_films))
        found = client.catalog("movie", "public-domain",
                               {"search": "caligari"})
        self.assertEqual([f.name for f in found],
                         ["The Cabinet of Dr. Caligari"])
        horror = client.catalog("movie", "public-domain",
                                {"genre": "Horror"})
        self.assertGreaterEqual(len(horror), 4)
        page = client.catalog("movie", "public-domain", {"skip": 6})
        self.assertEqual(len(page), len(FILMS) - 6)

    def test_meta_stream_subtitles(self):
        client = self.client()
        film_id = ID_PREFIX + "nosferatu-1922"
        meta = client.meta("movie", film_id)
        self.assertEqual(meta.director, ["F. W. Murnau"])
        self.assertEqual(meta.release_info, "1922")
        streams = client.streams("movie", film_id)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0].kind, "url")
        self.assertIn("archive.org/download/", streams[0].url)
        subs = client.subtitles("movie", film_id,
                                {"videoHash": "abc", "videoSize": 123})
        self.assertEqual(subs[0].lang, "eng")

    def test_http_errors_surface_status(self):
        client = self.client()
        with self.assertRaises(AddonHTTPError) as cm:
            client.meta("movie", ID_PREFIX + "nope-1900")
        self.assertEqual(cm.exception.status, 404)
        with self.assertRaises(AddonHTTPError) as cm:
            client.catalog("movie", "unknown-catalog")
        self.assertEqual(cm.exception.status, 404)

    def test_loopback_bypasses_env_proxy(self):
        # urllib routes 127.0.0.1 through http_proxy unless NO_PROXY
        # lists it; a local addon must still be reached directly.
        env = {"http_proxy": "http://127.0.0.1:9",
               "https_proxy": "http://127.0.0.1:9",
               "NO_PROXY": "", "no_proxy": ""}
        with mock.patch.dict(os.environ, env):
            manifest = AddonClient(self.base, timeout=15).manifest()
        self.assertEqual(manifest.id,
                         "org.torra.example.public-domain")

    def test_head_and_cors_headers(self):
        req = urllib.request.Request(self.server.manifest_url,
                                     method="HEAD")
        with urllib.request.urlopen(req, timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers["Access-Control-Allow-Origin"],
                             "*")
            self.assertEqual(resp.read(), b"")


class StubAddon:
    """Raw stub server returning canned (possibly broken) responses."""

    def __init__(self, routes):
        # routes: path -> (status, body_bytes) or callable(handler)
        outer = self

        class Handler(BaseHTTPRequestHandler):
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                action = outer.routes.get(self.path)
                if action is None:
                    try:
                        self.send_response(404)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"{}")
                    except ConnectionError:
                        pass
                    return
                if callable(action):
                    action(self)
                    return
                status, body = action
                try:
                    self.send_response(status)
                    self.send_header("Content-Type",
                                     "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except ConnectionError:
                    pass

        self.routes = routes
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._stopped = False
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        self.base = f"http://{host}:{port}"

    def stop(self):
        # Idempotent, with the serve thread joined and verified.
        if self._stopped:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            raise AssertionError("stub server thread did not stop")
        self._stopped = True


class TestClientValidation(unittest.TestCase):
    def run_stub(self, routes):
        stub = StubAddon(routes)
        self.addCleanup(stub.stop)
        return AddonClient(stub.base, timeout=15)

    def test_invalid_json_and_shape(self):
        client = self.run_stub({
            "/manifest.json": (200, b"not json"),
            "/catalog/movie/top.json": (200, b'{"wrong": []}'),
            "/meta/movie/tt1.json": (200, b'{"meta": {"id": "tt1"}}'),
            "/stream/movie/tt1.json": (200, b'{"streams": [{}]}'),
            "/subtitles/movie/tt1.json": (200, b'[]'),
        })
        with self.assertRaises(AddonProtocolError):
            client.manifest()
        with self.assertRaises(AddonProtocolError):
            client.catalog("movie", "top")
        with self.assertRaises(AddonProtocolError):
            client.meta("movie", "tt1")
        with self.assertRaises(AddonProtocolError):
            client.streams("movie", "tt1")
        with self.assertRaises(AddonProtocolError):
            client.subtitles("movie", "tt1")

    def test_http_500(self):
        client = self.run_stub(
            {"/manifest.json": (500, b'{"error": "boom"}')})
        with self.assertRaises(AddonHTTPError) as cm:
            client.manifest()
        self.assertEqual(cm.exception.status, 500)
        self.assertIn("boom", cm.exception.body)

    def test_response_size_cap(self):
        big = json.dumps({"id": "x", "version": "1", "name": "X",
                          "pad": "y" * 5000}).encode("utf-8")
        stub = StubAddon({"/manifest.json": (200, big)})
        self.addCleanup(stub.stop)
        client = AddonClient(stub.base, timeout=15, max_bytes=1024)
        with self.assertRaises(AddonProtocolError):
            client.manifest()

    def test_timeout(self):
        def slow(handler):
            time.sleep(1.0)
            body = b"{}"
            try:
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)
            except ConnectionError:
                pass

        client = self.run_stub({"/manifest.json": slow})
        with self.assertRaises(AddonTimeoutError):
            client.manifest(timeout=0.1)

    def test_connection_refused_and_bad_url(self):
        stub = StubAddon({})
        base = stub.base
        stub.stop()  # nothing listening now
        # POSIX refuses instantly; Windows runners may drop the SYN
        # and surface a connect timeout instead. Both prove the
        # client reports an unreachable addon, never hangs.
        with self.assertRaises(
                (AddonConnectionError, AddonTimeoutError)):
            AddonClient(base, timeout=2).manifest()
        for bad in ("ftp://example.invalid", "not-a-url", ""):
            with self.assertRaises(ValueError, msg=bad):
                AddonClient(bad)
        # torra:// install form is accepted and normalized.
        client = AddonClient("torra://example.invalid/addon/"
                             "manifest.json")
        self.assertEqual(client.manifest_url,
                         "https://example.invalid/addon/manifest.json")
        self.assertEqual(client.transport_url,
                         "torra://example.invalid/addon/manifest.json")



class TestAddonServerLifecycle(unittest.TestCase):
    def test_stop_before_start_and_repeated_stop(self):
        server = AddonServer(build_router())
        server.stop()  # must not wait for a serve loop that never ran
        server.stop()  # idempotent
        with self.assertRaises(RuntimeError):
            server.start()

    def test_start_stop_repeated_stop_joins_thread(self):
        server = AddonServer(build_router())
        self.assertEqual(server.start(), server.url)
        self.assertEqual(server.start(), server.url)  # idempotent
        server.stop()
        self.assertFalse(server._thread.is_alive())
        server.stop()  # idempotent

    def test_handler_disables_nagle(self):
        self.assertTrue(
            make_handler(build_router()).disable_nagle_algorithm)

if __name__ == "__main__":
    unittest.main()
