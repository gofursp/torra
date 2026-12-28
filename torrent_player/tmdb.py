"""TMDB metadata provider (poster, rating, synopsis, IMDb ID).

TMDB's API has no keyless tier -- verified live 2026-12-28:
``GET https://api.themoviedb.org/3/trending/movie/week`` without a
key returns HTTP 401 ``Invalid API key: You must be granted a valid
key.``  So this provider only activates when the user pastes their
own free TMDB API key (v3 ``api_key`` or v4 read token) into
Settings; without a key Torra's catalog comes from the seeded
Cinemeta addon instead, which needs no key.  Either way every item
carries its ``imdb_id`` -- that id, not the title text, is the key
stream addons are queried with, because torrent indexers match on
it exactly.

Item ids from this provider look like ``tmdb:movie:693134`` /
``tmdb:series:1396``; the IMDb id rides along separately.
"""
from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

__all__ = ["TmdbClient", "TmdbError", "TmdbCatalogSource"]

_API_BASE = "https://api.themoviedb.org/3"
_IMAGE_BASE = "https://image.tmdb.org/t/p/w500"
_MAX_ITEMS = 50
_MAX_SEASONS = 20


class TmdbError(Exception):
    """TMDB unreachable, unauthorized, or malformed response."""


class TmdbClient:
    """Minimal TMDB v3 client; ``transport`` is injectable for tests.

    ``transport(url, headers) -> (status, body_bytes)``; the default
    uses urllib with a timeout and size cap.  A key containing dots
    and long enough to be a JWT is sent as a v4 Bearer token,
    anything else as the v3 ``api_key`` query parameter.
    """

    def __init__(self, api_key: str, language: str = "en-US",
                 timeout: float = 15.0,
                 transport: Callable | None = None):
        self.api_key = (api_key or "").strip()
        if not self.api_key:
            raise ValueError("TMDB API key is required")
        self.language = language
        self.timeout = timeout
        self._transport = transport
        self._genres: dict[str, dict[int, str]] = {}
        self._lock = threading.RLock()

    @property
    def _is_bearer(self) -> bool:
        return self.api_key.count(".") >= 2 and len(self.api_key) > 50

    def _get(self, path: str, params: dict | None = None) -> dict:
        query = {"language": self.language}
        if params:
            query.update(params)
        headers = {"Accept": "application/json",
                   "User-Agent": "Torra/0.2 (tmdb-client)"}
        if self._is_bearer:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            query["api_key"] = self.api_key
        url = _API_BASE + path + "?" + urllib.parse.urlencode(query)
        if self._transport is not None:
            status, body = self._transport(url, headers)
        else:
            status, body = self._fetch(url, headers)
        if status == 401:
            raise TmdbError(
                "TMDB menolak API key (401). Periksa key di "
                "Pengaturan, atau kosongkan untuk memakai katalog "
                "bawaan tanpa key.")
        if status != 200:
            raise TmdbError(f"TMDB HTTP {status} untuk {path}")
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise TmdbError(f"respons TMDB bukan JSON valid: {exc}") \
                from exc
        if not isinstance(data, dict):
            raise TmdbError("respons TMDB bukan objek JSON")
        return data

    def _fetch(self, url: str, headers: dict) -> tuple[int, bytes]:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req,
                                        timeout=self.timeout) as resp:
                return resp.status, resp.read(10 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read(65536)
            finally:
                exc.close()
        except (TimeoutError, socket.timeout) as exc:
            raise TmdbError(f"timeout menghubungi TMDB: {exc}") from exc
        except urllib.error.URLError as exc:
            raise TmdbError(f"tidak bisa menghubungi TMDB: "
                            f"{exc.reason}") from exc
        except ConnectionError as exc:
            raise TmdbError(f"tidak bisa menghubungi TMDB: {exc}") \
                from exc

    # -- genres -------------------------------------------------------
    def _genre_map(self, kind: str) -> dict[int, str]:
        with self._lock:
            cached = self._genres.get(kind)
            if cached is not None:
                return cached
            try:
                data = self._get(f"/genre/{kind}/list")
                mapping = {int(g["id"]): str(g["name"])
                           for g in data.get("genres") or []
                           if isinstance(g, dict) and "id" in g}
            except TmdbError:
                mapping = {}
            self._genres[kind] = mapping
            return mapping

    # -- item shaping -------------------------------------------------
    def _item(self, raw: dict, kind: str) -> dict | None:
        tmdb_id = raw.get("id")
        title = raw.get("title") or raw.get("name")
        if not tmdb_id or not title:
            return None
        date = raw.get("release_date") or raw.get("first_air_date") or ""
        poster = raw.get("poster_path")
        genre_ids = raw.get("genre_ids") or []
        genres = [g["name"] for g in raw.get("genres") or []
                  if isinstance(g, dict) and g.get("name")]
        if not genres and genre_ids:
            mapping = self._genre_map(
                "movie" if kind == "movie" else "tv")
            genres = [mapping[i] for i in genre_ids if i in mapping]
        runtime = raw.get("runtime")
        if runtime is None:
            runtimes = raw.get("episode_run_time") or []
            runtime = runtimes[0] if runtimes else None
        return {
            "id": f"tmdb:{kind}:{tmdb_id}",
            "type": kind,
            "name": title,
            "poster": _IMAGE_BASE + poster if poster else None,
            "year": date[:4] or None,
            "genres": genres,
            "rating": raw.get("vote_average") or None,
            "overview": raw.get("overview") or None,
            "runtime": runtime,
            "imdb_id": raw.get("imdb_id"),
        }

    def _results(self, data: dict, kind: str) -> list[dict]:
        items = []
        for raw in (data.get("results") or [])[:_MAX_ITEMS]:
            if isinstance(raw, dict):
                item = self._item(raw, kind)
                if item:
                    items.append(item)
        return items

    # -- catalog ------------------------------------------------------
    def trending(self, kind: str) -> list[dict]:
        segment = "movie" if kind == "movie" else "tv"
        return self._results(
            self._get(f"/trending/{segment}/week"), kind)

    def search(self, query: str, kind: str | None = None) -> list[dict]:
        if kind in ("movie", "series"):
            segment = "movie" if kind == "movie" else "tv"
            return self._results(
                self._get(f"/search/{segment}", {"query": query}), kind)
        items: list[dict] = []
        data = self._get("/search/multi", {"query": query})
        for raw in (data.get("results") or [])[:_MAX_ITEMS]:
            if not isinstance(raw, dict):
                continue
            media = raw.get("media_type")
            if media == "movie":
                item = self._item(raw, "movie")
            elif media == "tv":
                item = self._item(raw, "series")
            else:
                continue
            if item:
                items.append(item)
        return items

    def meta(self, kind: str, tmdb_id: str) -> dict | None:
        """Full detail incl. IMDb ID; series get an episode list
        whose ids are ``<imdb_id>:<season>:<episode>`` -- exactly
        what stream addons are queried with."""
        segment = "movie" if kind == "movie" else "tv"
        data = self._get(f"/{segment}/{tmdb_id}",
                         {"append_to_response": "external_ids"})
        item = self._item(data, kind)
        if item is None:
            return None
        external = data.get("external_ids") or {}
        item["imdb_id"] = data.get("imdb_id") or external.get("imdb_id")
        item["videos"] = []
        if kind == "series" and item["imdb_id"]:
            seasons = min(int(data.get("number_of_seasons") or 0),
                          _MAX_SEASONS)
            for season in range(1, seasons + 1):
                try:
                    detail = self._get(
                        f"/tv/{tmdb_id}/season/{season}")
                except TmdbError:
                    continue  # partial episode list beats none
                for ep in detail.get("episodes") or []:
                    number = ep.get("episode_number")
                    if number is None:
                        continue
                    item["videos"].append({
                        "id": f'{item["imdb_id"]}:{season}:{number}',
                        "title": ep.get("name") or "",
                        "season": season,
                        "episode": number,
                        "released": ep.get("air_date"),
                        "overview": ep.get("overview"),
                    })
        return item


class TmdbCatalogSource:
    """CatalogSource-shaped wrapper; errors land in ``last_errors``
    so the UI can fall back to the keyless addon catalog honestly."""

    def __init__(self, client: TmdbClient):
        self.client = client
        self.last_errors: list[dict] = []

    def _guard(self, fn) -> list[dict]:
        self.last_errors = []
        try:
            return fn()
        except TmdbError as exc:
            self.last_errors.append(
                {"addon": "TMDB", "url": _API_BASE, "error": str(exc)})
            return []

    def browse(self, type: str | None = None,
               genre: str | None = None) -> list[dict]:
        kinds = [type] if type in ("movie", "series") \
            else ["movie", "series"]
        return self._guard(lambda: [
            item for kind in kinds
            for item in self.client.trending(kind)])

    def search(self, query: str,
               type: str | None = None) -> list[dict]:
        return self._guard(lambda: self.client.search(query, type))

    def meta(self, type: str, item_id: str) -> dict | None:
        self.last_errors = []
        tmdb_id = item_id.rsplit(":", 1)[-1]
        try:
            return self.client.meta(type, tmdb_id)
        except TmdbError as exc:
            self.last_errors.append(
                {"addon": "TMDB", "url": _API_BASE, "error": str(exc)})
            return None
