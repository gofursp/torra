"""Live catalog from installed addons + bundled default addons.

Out of the box Torra seeds two public, key-free addons (verified
live 2026-12-28, both manifest HTTP 200):

* Cinemeta -- movie/series metadata catalog (poster, IMDb rating,
  year, synopsis) with popular rows and title search.
* Torrentio -- torrent stream sources for a title/episode id.

Seeding happens once, only when no addon is installed yet, and is
recorded in state (``defaults_seeded``) so removing the defaults is
a durable user choice.  If seeding fails (offline first run) the
flag stays unset and the next start retries; the catalog then
reports the failure honestly instead of pretending to be empty.

``AddonCatalog`` is the facade the web UI consumes: browse/search
come from TMDB when the user set an API key in Settings, else from
the installed addons' catalogs (Cinemeta by default); ``get``
resolves full meta including the IMDb ID, and ``streams``
aggregates stream addons queried by that IMDb ID, parsed
(quality / seeds / size) and sorted by seeders.
"""
from __future__ import annotations

import re
import threading
from typing import Any, Callable, Mapping

__all__ = [
    "DEFAULT_ADDON_URLS",
    "seed_default_addons",
    "parse_stream_info",
    "AddonCatalogSource",
    "AddonCatalog",
]

#: Public default addons, no API key.  Manifest URLs.
DEFAULT_ADDON_URLS = (
    "https://v3-cinemeta.strem.io/manifest.json",
    "https://torrentio.strem.fun/manifest.json",
)

_CATALOG_TYPES = ("movie", "series")
_MAX_PER_CATALOG = 50
_MAX_STREAMS = 100


def seed_default_addons(state: Any,
                        client_factory: Callable | None = None) -> dict:
    """Install the default addons once, when none are installed.

    Returns ``{"installed": [...], "errors": [...], "skipped": bool}``.
    Never raises for a network failure: an offline first run leaves
    ``defaults_seeded`` unset so a later start retries.
    """
    result: dict[str, Any] = {"installed": [], "errors": [],
                              "skipped": False}
    if getattr(state, "defaults_seeded", False) or state.addons():
        result["skipped"] = True
        return result
    for url in DEFAULT_ADDON_URLS:
        try:
            entry = state.install_addon(url,
                                        client_factory=client_factory)
            result["installed"].append(entry)
        except Exception as exc:  # offline / addon down: retry later
            result["errors"].append({"url": url, "error": str(exc)})
    if result["installed"] and not result["errors"]:
        mark = getattr(state, "mark_defaults_seeded", None)
        if callable(mark):
            mark()
    return result


# ------------------------------------------------------------ stream info
_SEEDS_RE = re.compile(r"👤\s*([\d,]+)")
_SIZE_RE = re.compile(r"💾\s*([\d.]+)\s*(TB|GB|MB|KB|B)\b", re.I)
_QUALITY_RE = re.compile(
    r"\b(4320p|2160p|1440p|1080p|720p|480p|360p|4k|8k)\b", re.I)
_SIZE_MULT = {"B": 1, "KB": 10**3, "MB": 10**6,
              "GB": 10**9, "TB": 10**12}


def parse_stream_info(stream: Mapping[str, Any]) -> dict:
    """Quality / seeders / size parsed from an addon stream label.

    Stream addons encode these in the human-readable name/title
    (e.g. ``Torrentio\\n4k HDR`` + ``👤 870 💾 6.93 GB``); missing
    pieces come back as ``None`` rather than a guessed value.
    """
    name = str(stream.get("name") or "")
    title = str(stream.get("title") or stream.get("description") or "")
    text = f"{name}\n{title}"
    quality = None
    # The name's second line is the addon's own quality label.
    lines = [ln.strip() for ln in name.splitlines() if ln.strip()]
    if len(lines) > 1:
        quality = lines[1]
    else:
        match = _QUALITY_RE.search(text)
        quality = match.group(1) if match else None
    seeds_match = _SEEDS_RE.search(text)
    seeds = int(seeds_match.group(1).replace(",", "")) \
        if seeds_match else None
    size_match = _SIZE_RE.search(text)
    size_text = size_bytes = None
    if size_match:
        size_text = f"{size_match.group(1)} {size_match.group(2).upper()}"
        size_bytes = int(float(size_match.group(1))
                         * _SIZE_MULT[size_match.group(2).upper()])
    return {"quality": quality, "seeds": seeds,
            "size": size_text, "size_bytes": size_bytes}


def _meta_to_item(meta: Any) -> dict:
    """Addon Meta (object or dict) -> CatalogItem-shaped dict."""
    get = (lambda k: meta.get(k)) if isinstance(meta, Mapping) \
        else (lambda k: getattr(meta, k, None))
    rating = get("imdb_rating") if not isinstance(meta, Mapping) \
        else meta.get("imdbRating", meta.get("imdb_rating"))
    return {
        "id": get("id"), "type": get("type"), "name": get("name"),
        "poster": get("poster"),
        "year": get("release_info") if not isinstance(meta, Mapping)
                else meta.get("releaseInfo"),
        "genres": list(get("genres") or []),
        "rating": rating,
        "overview": get("description"),
        "runtime": get("runtime"),
        "imdb_id": (meta.get("imdb_id") if isinstance(meta, Mapping)
                    else getattr(meta, "imdb_id", None))
                   or (str(get("id")).split(":")[0]
                       if str(get("id") or "").startswith("tt")
                       else None),
    }


def _stream_to_dict(stream: Any, addon_name: str) -> dict:
    if isinstance(stream, Mapping):
        data = dict(stream)
    else:
        data = stream.to_dict()
    info = parse_stream_info(data)
    return {
        "addon": addon_name,
        "name": data.get("name"),
        "title": data.get("title") or data.get("description"),
        "quality": info["quality"],
        "seeds": info["seeds"],
        "size": info["size"],
        "size_bytes": info["size_bytes"],
        # The exact payload the playback path consumes.
        "stream": {k: data[k] for k in
                   ("name", "title", "url", "infoHash", "fileIdx",
                    "sources", "ytId", "externalUrl")
                   if data.get(k) is not None},
    }


class AddonCatalogSource:
    """CatalogSource over the addons installed in ``state``.

    Clients are cached per addon URL (manifest included), and the
    installed list is re-read on every call, so installing/removing
    an addon in Settings takes effect without a restart.  A failing
    addon is skipped and recorded in ``last_errors`` -- one offline
    addon must not blank the whole catalog, but the UI can still
    say honestly that a source could not be reached.
    """

    def __init__(self, state: Any,
                 client_factory: Callable | None = None,
                 timeout: float = 15.0):
        self._state = state
        self._factory = client_factory
        self._timeout = timeout
        self._clients: dict[str, Any] = {}
        self._lock = threading.RLock()
        self.last_errors: list[dict] = []

    def _client(self, url: str) -> Any:
        with self._lock:
            client = self._clients.get(url)
            if client is None:
                if self._factory is not None:
                    client = self._factory(url)
                else:
                    from .addons import AddonClient
                    client = AddonClient(url, timeout=self._timeout)
                self._clients[url] = client
            return client

    def _installed(self) -> list[tuple[dict, Any]]:
        out = []
        for addon in self._state.addons():
            url = addon.get("url") or addon.get("manifest_url")
            if url:
                out.append((addon, self._client(url)))
        return out

    def _record(self, addon: dict, exc: Exception) -> None:
        self.last_errors.append({
            "addon": addon.get("name") or addon.get("id") or "?",
            "url": addon.get("url") or addon.get("manifest_url"),
            "error": str(exc),
        })

    @staticmethod
    def _catalogs_for(manifest: Any, type: str | None,
                      need_extra: str | None = None) -> list:
        """One catalog per type: 'top' preferred, no required extras
        (unless searching, where the search extra is the point)."""
        chosen: dict[str, Any] = {}
        for catalog in getattr(manifest, "catalogs", []) or []:
            if type is not None and catalog.type != type:
                continue
            if type is None and catalog.type not in _CATALOG_TYPES:
                continue
            extras = catalog.extra_names
            if need_extra is not None and need_extra not in extras:
                continue
            required = [e.name for e in catalog.extra if e.is_required]
            if need_extra is None and required:
                continue
            current = chosen.get(catalog.type)
            if current is None or catalog.id == "top":
                chosen[catalog.type] = catalog
        return list(chosen.values())

    def browse(self, type: str | None = None,
               genre: str | None = None) -> list[dict]:
        self.last_errors = []
        items: list[dict] = []
        for addon, client in self._installed():
            try:
                manifest = client.manifest()
                for catalog in self._catalogs_for(manifest, type):
                    extra = {"genre": genre} if genre and \
                        "genre" in catalog.extra_names else None
                    metas = client.catalog(catalog.type, catalog.id,
                                           extra)
                    items.extend(_meta_to_item(m)
                                 for m in metas[:_MAX_PER_CATALOG])
            except Exception as exc:
                self._record(addon, exc)
        return items

    def search(self, query: str,
               type: str | None = None) -> list[dict]:
        self.last_errors = []
        items: list[dict] = []
        for addon, client in self._installed():
            try:
                manifest = client.manifest()
                for catalog in self._catalogs_for(
                        manifest, type, need_extra="search"):
                    metas = client.catalog(
                        catalog.type, catalog.id, {"search": query})
                    items.extend(_meta_to_item(m)
                                 for m in metas[:_MAX_PER_CATALOG])
            except Exception as exc:
                self._record(addon, exc)
        return items

    def meta(self, type: str, item_id: str) -> dict | None:
        """Full meta (synopsis, rating, episodes) or None."""
        self.last_errors = []
        for addon, client in self._installed():
            try:
                if not client.supports("meta", type, item_id):
                    continue
                meta = client.meta(type, item_id)
            except Exception as exc:
                self._record(addon, exc)
                continue
            item = _meta_to_item(meta)
            videos = []
            for video in getattr(meta, "videos", []) or []:
                videos.append({
                    "id": video.id,
                    "title": video.title
                             or video.unknown.get("name") or "",
                    "season": video.season,
                    "episode": video.episode,
                    "released": video.released,
                    "overview": video.overview,
                })
            item["videos"] = videos
            return item
        return None

    def streams(self, type: str, item_id: str) -> list[dict]:
        """Torrent/direct sources for a title or episode id,
        de-duplicated and sorted by seeders (unknown seeds last)."""
        self.last_errors = []
        found: list[dict] = []
        seen: set[tuple] = set()
        for addon, client in self._installed():
            try:
                if not client.supports("stream", type, item_id):
                    continue
                streams = client.streams(type, item_id)
            except Exception as exc:
                self._record(addon, exc)
                continue
            for stream in streams:
                entry = _stream_to_dict(
                    stream, addon.get("name") or addon.get("id") or "?")
                payload = entry["stream"]
                key = (payload.get("infoHash"), payload.get("fileIdx"),
                       payload.get("url"))
                if key in seen:
                    continue
                seen.add(key)
                found.append(entry)
        found.sort(key=lambda e: (e["seeds"] is None,
                                  -(e["seeds"] or 0)))
        return found[:_MAX_STREAMS]


class AddonCatalog:
    """Web-UI facade: addon catalog + persisted library/progress.

    ``catalog()``/``search()`` come from the installed addons (the
    seeded defaults out of the box); ``library``/``continue_watching``
    are the CatalogService stores sharing the state file, so the
    write API persists exactly as before.
    """

    def __init__(self, state: Any, storage_path: Any = None,
                 client_factory: Callable | None = None,
                 tmdb_transport: Callable | None = None):
        from .catalog import CatalogService
        self.state = state
        self.source = AddonCatalogSource(
            state, client_factory=client_factory)
        self._tmdb_transport = tmdb_transport
        self._tmdb_source: Any = None
        self._tmdb_key = ""
        self._service = CatalogService(sources=[self.source],
                                       storage_path=storage_path)
        self.library = self._service.library
        self.continue_watching = self._service.continue_watching

    def _tmdb(self):
        """TMDB source when the user set an API key, else None.

        Rebuilt when the key changes in Settings; without a key the
        keyless Cinemeta addon catalog is the metadata provider
        (TMDB itself answers 401 without a key -- no keyless tier).
        """
        settings = getattr(self.state, "settings", {}) or {}
        key = str(settings.get("tmdb_api_key") or "").strip()
        if not key:
            self._tmdb_source = None
            self._tmdb_key = ""
            return None
        if self._tmdb_source is None or key != self._tmdb_key:
            from .tmdb import TmdbCatalogSource, TmdbClient
            self._tmdb_source = TmdbCatalogSource(TmdbClient(
                key, transport=self._tmdb_transport))
            self._tmdb_key = key
        return self._tmdb_source

    @property
    def last_errors(self) -> list[dict]:
        errors = list(self.source.last_errors)
        if self._tmdb_source is not None:
            errors = list(self._tmdb_source.last_errors) + errors
        return errors

    def catalog(self) -> list:
        tmdb = self._tmdb()
        if tmdb is not None:
            from .catalog import _normalize_items
            items = _normalize_items(tmdb.browse())
            if items:
                return items
            # TMDB configured but failing: fall back, errors kept.
        return self._service.browse()

    def search(self, query: str) -> list:
        tmdb = self._tmdb()
        if tmdb is not None:
            from .catalog import _normalize_items
            items = _normalize_items(tmdb.search(query))
            if items:
                return items
        return self._service.search(query)

    def get(self, item_id: str, type: str | None = None) -> dict | None:
        """Detail meta; tries movie then series when type is unknown
        (an IMDb-style id alone does not say which it is)."""
        if item_id.startswith("tmdb:"):
            tmdb = self._tmdb()
            if tmdb is None:
                return None
            kind = type or item_id.split(":")[1]
            return tmdb.meta(kind, item_id)
        types = [type] if type else list(_CATALOG_TYPES)
        for kind in types:
            item = self.source.meta(kind, item_id)
            if item is not None:
                return item
        return None

    def streams(self, type: str, item_id: str) -> list[dict]:
        return self.source.streams(type, item_id)
