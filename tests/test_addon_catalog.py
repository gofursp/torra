"""Default-addon seeding, addon catalog, TMDB provider, stream list.

No network: addon clients and the TMDB transport are fakes shaped
like the real services (Cinemeta catalog/meta, Torrentio streams,
TMDB trending/search/detail), verified live separately.
"""
import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
for _var in ("NO_PROXY", "no_proxy"):
    _hosts = [h for h in os.environ.get(_var, "").split(",") if h]
    for _host in ("127.0.0.1", "localhost"):
        if _host not in _hosts:
            _hosts.append(_host)
    os.environ[_var] = ",".join(_hosts)

from torrent_player.addon_catalog import (
    AddonCatalog, parse_stream_info, seed_default_addons)
from torrent_player.addons import Manifest, Meta, Stream
from torrent_player.state import TorraState
from torrent_player.tmdb import TmdbClient, TmdbError
from torrent_player.webui import WebUIServer

HASH_A = "a" * 40
HASH_B = "b" * 40


def manifest(id_, name, resources, catalogs=()):
    return Manifest.from_dict({
        "id": id_, "name": name, "version": "1.0",
        "resources": resources, "types": ["movie", "series"],
        "catalogs": list(catalogs),
        "idPrefixes": ["tt"],
    })


META_CATALOGS = [
    {"type": "movie", "id": "top", "name": "Popular",
     "extra": [{"name": "search"}, {"name": "genre"}],
     "extraSupported": ["search", "genre", "skip"]},
    {"type": "series", "id": "top", "name": "Popular",
     "extra": [{"name": "search"}],
     "extraSupported": ["search", "skip"]},
    {"type": "movie", "id": "year", "name": "New",
     "extra": [{"name": "genre", "isRequired": True}],
     "extraSupported": ["genre", "skip"]},
]


class FakeMetaClient:
    """Cinemeta-shaped: catalog + meta, no streams."""

    def __init__(self, url):
        self.base_url = url.replace("/manifest.json", "")
        self.manifest_url = self.base_url + "/manifest.json"
        self.calls = []

    def manifest(self):
        return manifest("com.example.meta", "MetaFake",
                        ["catalog", "meta"], META_CATALOGS)

    def supports(self, resource, type=None, id=None):
        return self.manifest().supports(resource, type, id)

    def catalog(self, type, id, extra=None):
        self.calls.append(("catalog", type, id, extra))
        if extra and extra.get("search"):
            return [Meta(id="tt1160419", type="movie", name="Dune",
                         poster="https://img/dune.jpg",
                         release_info="2021", imdb_rating=8.0,
                         description="Paul Atreides.",
                         genres=["Sci-Fi"], runtime="155 min")]
        return [Meta(id="tt1160419", type="movie", name="Dune",
                     poster="https://img/dune.jpg",
                     release_info="2021", imdb_rating=8.0,
                     description="Paul Atreides.",
                     genres=["Sci-Fi"], runtime="155 min"),
                Meta(id="tt0903747", type="series",
                     name="Breaking Bad", release_info="2008-2013",
                     imdb_rating=9.5, genres=["Drama"])]

    def meta(self, type, id):
        self.calls.append(("meta", type, id))
        if id == "tt0903747":
            return Meta.from_dict({
                "id": id, "type": "series", "name": "Breaking Bad",
                "imdbRating": "9.5", "description": "Chemistry.",
                "videos": [{"id": "tt0903747:1:1", "name": "Pilot",
                            "season": 1, "episode": 1}]})
        return Meta(id=id, type=type, name="Dune", imdb_rating=8.0,
                    description="Paul Atreides.", runtime="155 min")


class FakeStreamClient:
    """Torrentio-shaped: streams only, seeders in the label."""

    def __init__(self, url):
        self.base_url = url.replace("/manifest.json", "")
        self.manifest_url = self.base_url + "/manifest.json"
        self.calls = []

    def manifest(self):
        return manifest("com.example.streams", "StreamFake",
                        [{"name": "stream",
                          "types": ["movie", "series"],
                          "idPrefixes": ["tt"]}])

    def supports(self, resource, type=None, id=None):
        return self.manifest().supports(resource, type, id)

    def streams(self, type, id):
        self.calls.append(("streams", type, id))
        return [
            Stream(name="StreamFake\n1080p", info_hash=HASH_A,
                   file_idx=0,
                   title="Dune 2021 1080p\n👤 50 💾 2.1 GB ⚙️ X"),
            Stream(name="StreamFake\n4k HDR", info_hash=HASH_B,
                   file_idx=0,
                   title="Dune 2021 2160p\n👤 870 💾 6.93 GB ⚙️ Y"),
            Stream(name="StreamFake\n720p", info_hash=HASH_A,
                   file_idx=0, title="dupe of A"),
        ]


class OfflineClient:
    def __init__(self, url):
        self.base_url = url.replace("/manifest.json", "")
        self.manifest_url = self.base_url + "/manifest.json"

    def manifest(self):
        raise ConnectionError("offline")


def factory_for(mapping):
    def factory(url):
        for needle, cls in mapping.items():
            if needle in url:
                return cls(url)
        raise AssertionError(f"unexpected addon url {url}")
    return factory


DEFAULT_FACTORY = factory_for(
    {"cinemeta": FakeMetaClient, "torrentio": FakeStreamClient})


class TestSeeding(unittest.TestCase):
    def test_seeds_once_and_removal_is_durable(self):
        state = TorraState()
        result = seed_default_addons(state,
                                     client_factory=DEFAULT_FACTORY)
        self.assertEqual(len(result["installed"]), 2)
        self.assertEqual(result["errors"], [])
        self.assertTrue(state.defaults_seeded)
        # Second start: no re-seed.
        again = seed_default_addons(state,
                                    client_factory=DEFAULT_FACTORY)
        self.assertTrue(again["skipped"])
        # User removes both: still no re-seed.
        for addon in list(state.addons()):
            self.assertTrue(state.remove_addon(addon["id"]))
        self.assertEqual(state.addons(), [])
        again = seed_default_addons(state,
                                    client_factory=DEFAULT_FACTORY)
        self.assertTrue(again["skipped"])
        self.assertEqual(state.addons(), [])

    def test_offline_seed_retries_later(self):
        state = TorraState()
        result = seed_default_addons(
            state, client_factory=factory_for(
                {"cinemeta": OfflineClient,
                 "torrentio": OfflineClient}))
        self.assertEqual(result["installed"], [])
        self.assertEqual(len(result["errors"]), 2)
        self.assertFalse(state.defaults_seeded)


class TestAddonCatalog(unittest.TestCase):
    def setUp(self):
        self.state = TorraState()
        seed_default_addons(self.state, client_factory=DEFAULT_FACTORY)
        self.catalog = AddonCatalog(
            self.state, client_factory=DEFAULT_FACTORY)

    def test_browse_has_poster_rating_imdb(self):
        items = self.catalog.catalog()
        dune = next(i for i in items if i.name == "Dune")
        self.assertEqual(dune.poster, "https://img/dune.jpg")
        self.assertEqual(dune.rating, 8.0)
        self.assertEqual(dune.year, 2021)
        self.assertEqual(dune.imdb_id, "tt1160419")
        self.assertIn("Paul", dune.overview)

    def test_search_across_addons(self):
        hits = self.catalog.search("Dune")
        self.assertTrue(any(i.name == "Dune" for i in hits))

    def test_streams_sorted_by_seeds_and_deduped(self):
        streams = self.catalog.streams("movie", "tt1160419")
        self.assertEqual([s["seeds"] for s in streams], [870, 50])
        self.assertEqual(streams[0]["quality"], "4k HDR")
        self.assertEqual(streams[0]["size"], "6.93 GB")
        self.assertEqual(streams[0]["stream"]["infoHash"], HASH_B)

    def test_parse_stream_info_missing_pieces(self):
        info = parse_stream_info({"name": "X", "title": "plain"})
        self.assertEqual(info, {"quality": None, "seeds": None,
                                "size": None, "size_bytes": None})

    def test_offline_addon_reported_not_blank(self):
        state = TorraState()
        state.install_addon("https://cinemeta.example/manifest.json",
                            client_factory=DEFAULT_FACTORY)
        catalog = AddonCatalog(
            state, client_factory=factory_for(
                {"cinemeta": OfflineClient}))
        self.assertEqual(catalog.catalog(), [])
        self.assertEqual(len(catalog.last_errors), 1)
        self.assertIn("offline", catalog.last_errors[0]["error"])


# --------------------------------------------------------------- TMDB
TMDB_ROUTES = {
    "/trending/movie/week": {"results": [{
        "id": 693134, "title": "Dune: Part Two",
        "poster_path": "/dune2.jpg", "release_date": "2024-03-01",
        "vote_average": 8.2, "overview": "Paul unites.",
        "genre_ids": [878]}]},
    "/trending/tv/week": {"results": [{
        "id": 1396, "name": "Breaking Bad",
        "poster_path": "/bb.jpg", "first_air_date": "2008-01-20",
        "vote_average": 8.9, "overview": "Chemistry.",
        "genre_ids": [18]}]},
    "/genre/movie/list": {"genres": [{"id": 878, "name": "Sci-Fi"}]},
    "/genre/tv/list": {"genres": [{"id": 18, "name": "Drama"}]},
    "/search/multi": {"results": [
        {"id": 693134, "media_type": "movie",
         "title": "Dune: Part Two", "release_date": "2024-03-01",
         "vote_average": 8.2, "overview": "Paul unites."},
        {"id": 42, "media_type": "person", "name": "Someone"}]},
    "/movie/693134": {
        "id": 693134, "title": "Dune: Part Two",
        "poster_path": "/dune2.jpg", "release_date": "2024-03-01",
        "vote_average": 8.2, "overview": "Paul unites.",
        "runtime": 166, "genres": [{"id": 878, "name": "Sci-Fi"}],
        "external_ids": {"imdb_id": "tt15239678"}},
    "/tv/1396": {
        "id": 1396, "name": "Breaking Bad",
        "first_air_date": "2008-01-20", "vote_average": 8.9,
        "overview": "Chemistry.", "number_of_seasons": 1,
        "episode_run_time": [49],
        "external_ids": {"imdb_id": "tt0903747"}},
    "/tv/1396/season/1": {"episodes": [
        {"episode_number": 1, "name": "Pilot",
         "air_date": "2008-01-21", "overview": "Walt."}]},
}


def fake_tmdb_transport(url, headers):
    path = "/" + url.split("/3/", 1)[1].split("?")[0]
    if "api_key=bad" in url:
        return 401, b'{"status_message":"Invalid API key"}'
    payload = TMDB_ROUTES.get(path)
    if payload is None:
        return 404, b"{}"
    return 200, json.dumps(payload).encode()


class TestTmdb(unittest.TestCase):
    def test_key_required_and_401_is_honest(self):
        with self.assertRaises(ValueError):
            TmdbClient("")
        client = TmdbClient("bad", transport=fake_tmdb_transport)
        with self.assertRaises(TmdbError) as ctx:
            client.trending("movie")
        self.assertIn("401", str(ctx.exception))

    def test_trending_search_meta_imdb(self):
        client = TmdbClient("key123", transport=fake_tmdb_transport)
        movies = client.trending("movie")
        self.assertEqual(movies[0]["id"], "tmdb:movie:693134")
        self.assertTrue(movies[0]["poster"].endswith("/dune2.jpg"))
        self.assertEqual(movies[0]["genres"], ["Sci-Fi"])
        hits = client.search("dune")
        self.assertEqual([h["name"] for h in hits],
                         ["Dune: Part Two"])  # person filtered
        meta = client.meta("movie", "693134")
        self.assertEqual(meta["imdb_id"], "tt15239678")
        series = client.meta("series", "1396")
        self.assertEqual(series["videos"][0]["id"], "tt0903747:1:1")

    def test_catalog_prefers_tmdb_with_key(self):
        state = TorraState()
        seed_default_addons(state, client_factory=DEFAULT_FACTORY)
        state.update_settings({"tmdb_api_key": "key123"})
        catalog = AddonCatalog(state,
                               client_factory=DEFAULT_FACTORY,
                               tmdb_transport=fake_tmdb_transport)
        names = [i.name for i in catalog.catalog()]
        self.assertIn("Dune: Part Two", names)
        detail = catalog.get("tmdb:movie:693134", "movie")
        self.assertEqual(detail["imdb_id"], "tt15239678")

    def test_tmdb_failure_falls_back_to_addons(self):
        state = TorraState()
        seed_default_addons(state, client_factory=DEFAULT_FACTORY)
        state.update_settings({"tmdb_api_key": "bad"})
        catalog = AddonCatalog(state,
                               client_factory=DEFAULT_FACTORY,
                               tmdb_transport=fake_tmdb_transport)
        names = [i.name for i in catalog.catalog()]
        self.assertIn("Dune", names)  # keyless addon catalog
        self.assertTrue(any(e["addon"] == "TMDB"
                            for e in catalog.last_errors))


class TestDetailPageStreams(unittest.TestCase):
    def fetch(self, url, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read().decode()
            finally:
                e.close()

    def test_click_title_lists_streams_and_play_posts_stream(self):
        state = TorraState()
        seed_default_addons(state, client_factory=DEFAULT_FACTORY)
        catalog = AddonCatalog(state, client_factory=DEFAULT_FACTORY)
        played = {}

        def playback(body):
            played.update(body)
            return {"status": "playing", "url": "http://127.0.0.1/x"}

        with WebUIServer(catalog, state=state,
                         playback_fn=playback) as server:
            base = server.url.rstrip("/")
            status, body = self.fetch(base + "/")
            self.assertEqual(status, 200)
            self.assertIn("Dune", body)
            self.assertIn("/item/tt1160419?type=movie", body)

            status, body = self.fetch(
                base + "/item/tt1160419?type=movie")
            self.assertEqual(status, 200)
            self.assertIn("Sumber Torrent (2)", body)
            self.assertIn("870 seeds", body)
            self.assertIn("4k HDR", body)
            self.assertIn("data-play-stream", body)

            status, body = self.fetch(
                base + "/api/streams/movie/tt1160419")
            data = json.loads(body)
            self.assertEqual(data["count"], 2)
            self.assertEqual(data["streams"][0]["seeds"], 870)

            stream = data["streams"][0]["stream"]
            status, body = self.fetch(base + "/api/play",
                                      {"stream": stream})
            self.assertEqual(status, 200)
            self.assertEqual(played["stream"]["infoHash"], HASH_B)

    def test_series_episode_picker(self):
        state = TorraState()
        seed_default_addons(state, client_factory=DEFAULT_FACTORY)
        catalog = AddonCatalog(state, client_factory=DEFAULT_FACTORY)
        with WebUIServer(catalog, state=state) as server:
            base = server.url.rstrip("/")
            status, body = self.fetch(
                base + "/item/tt0903747?type=series")
            self.assertEqual(status, 200)
            self.assertIn("S1E1", body)
            self.assertIn("Pilih episode", body)


if __name__ == "__main__":
    unittest.main()
