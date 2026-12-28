"""addon-style addon protocol: models, client, and local server.

An addon is a plain HTTP JSON service.  The contract (same shape as
the addon protocol, so existing addons are close to compatible):

    GET /manifest.json                          -> Manifest
    GET /catalog/{type}/{id}.json               -> {"metas": [Meta, ...]}
    GET /catalog/{type}/{id}/{extra}.json       -> same, extra = k=v&k=v
    GET /meta/{type}/{id}.json                  -> {"meta": Meta}
    GET /stream/{type}/{id}.json                -> {"streams": [Stream, ...]}
    GET /subtitles/{type}/{id}.json             -> {"subtitles": [Subtitle, ...]}
    GET /subtitles/{type}/{id}/{extra}.json     -> same, with extra

``{id}`` is an opaque content id (``tt0063350`` for IMDb-style ids,
``tt0903747:1:1`` for a series episode, or an addon-private prefix
such as ``torra-pd:...`` declared in the manifest's ``idPrefixes``).

Three layers, stdlib only:

* Models -- dataclasses with ``to_dict``/``from_dict``.  ``from_dict``
  validates required fields and types and raises
  :class:`AddonProtocolError` on bad input; unknown fields are kept
  in ``extra`` and round-tripped, so newer addon fields survive.
* :class:`AddonClient` -- talks to a remote (or local) addon over
  HTTP with a timeout, a response-size cap, and full validation of
  every response before it reaches the catalog layer.
* :class:`AddonRouter` + :class:`AddonServer` -- serve a local addon
  from Python callables, e.g. the bundled example addon or a future
  torrent-index addon feeding streams into the playback core.

A stream either carries a direct ``url``, a torrent ``infoHash``
(+ ``fileIdx``/``sources``) for the piece scheduler, a ``ytId``, or
an ``externalUrl`` to open elsewhere.
"""
from __future__ import annotations

import json
import re
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Iterable, Mapping

__all__ = [
    "AddonError", "AddonHTTPError", "AddonProtocolError",
    "AddonTimeoutError", "AddonConnectionError",
    "CatalogExtra", "Catalog", "Resource", "Manifest",
    "Video", "Meta", "MetaPreview", "Stream", "Subtitle",
    "AddonClient", "AddonRouter", "AddonServer", "make_handler",
]

RESOURCES = ("catalog", "meta", "stream", "subtitles")


# ---------------------------------------------------------------- errors
class AddonError(Exception):
    """Base class for every addon failure."""


class AddonHTTPError(AddonError):
    """The addon answered with a non-2xx status."""

    def __init__(self, status: int, url: str, body: str = ""):
        self.status = status
        self.url = url
        self.body = body
        super().__init__(f"HTTP {status} from {url}"
                         + (f": {body[:200]}" if body else ""))


class AddonProtocolError(AddonError):
    """The addon answered, but not with valid protocol JSON."""


class AddonTimeoutError(AddonError):
    """The addon did not answer within the timeout."""


class AddonConnectionError(AddonError):
    """The addon could not be reached at all (DNS, refused, TLS...)."""


# ------------------------------------------------------- validation helpers
def _ctx(ctx: str, msg: str) -> AddonProtocolError:
    return AddonProtocolError(f"{ctx}: {msg}")


def _require_dict(data, ctx: str) -> dict:
    if not isinstance(data, dict):
        raise _ctx(ctx, f"expected JSON object, got {type(data).__name__}")
    return data


def _req_str(d: dict, key: str, ctx: str) -> str:
    v = d.get(key)
    if not isinstance(v, str) or not v.strip():
        raise _ctx(ctx, f"missing or empty required string field {key!r}")
    return v


def _opt_str(d: dict, key: str, ctx: str) -> str | None:
    v = d.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise _ctx(ctx, f"field {key!r} must be a string")
    return v or None


def _str_list(d: dict, key: str, ctx: str) -> list[str]:
    v = d.get(key)
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise _ctx(ctx, f"field {key!r} must be a list of strings")
    return list(v)


def _opt_int(d: dict, key: str, ctx: str) -> int | None:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise _ctx(ctx, f"field {key!r} must be an integer")
    return v


def _opt_float(d: dict, key: str, ctx: str) -> float | None:
    v = d.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise _ctx(ctx, f"field {key!r} must be a number")
    try:  # real addons often send imdbRating as a string
        return float(v)
    except (TypeError, ValueError):
        raise _ctx(ctx, f"field {key!r} must be a number, got {v!r}")


def _opt_dict(d: dict, key: str, ctx: str) -> dict:
    v = d.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise _ctx(ctx, f"field {key!r} must be an object")
    return dict(v)


def _split(d: dict, known: set[str]) -> dict:
    """Unknown fields, kept verbatim for round-tripping."""
    return {k: v for k, v in d.items() if k not in known}


def _clean(d: dict) -> dict:
    """Drop None / empty-list / empty-dict values for serialization."""
    return {k: v for k, v in d.items()
            if v is not None and v != [] and v != {}}


# ------------------------------------------------------------------ models
@dataclass
class CatalogExtra:
    """One extra parameter a catalog accepts (search, genre, skip...)."""
    name: str
    is_required: bool = False
    options: list[str] | None = None
    options_limit: int | None = None

    @classmethod
    def from_dict(cls, data, ctx: str = "catalog extra") -> "CatalogExtra":
        d = _require_dict(data, ctx)
        return cls(
            name=_req_str(d, "name", ctx),
            is_required=bool(d.get("isRequired", False)),
            options=_str_list(d, "options", ctx) or None,
            options_limit=_opt_int(d, "optionsLimit", ctx),
        )

    def to_dict(self) -> dict:
        return _clean({
            "name": self.name,
            "isRequired": self.is_required or None,
            "options": self.options,
            "optionsLimit": self.options_limit,
        })


@dataclass
class Catalog:
    """A browsable row declared in the manifest, e.g. movie/top."""
    type: str
    id: str
    name: str
    extra: list[CatalogExtra] = field(default_factory=list)
    extra_supported: list[str] = field(default_factory=list)
    unknown: dict = field(default_factory=dict)

    def __post_init__(self):
        self.extra = [e if isinstance(e, CatalogExtra)
                      else CatalogExtra.from_dict(e) for e in self.extra]

    @classmethod
    def from_dict(cls, data, ctx: str = "catalog") -> "Catalog":
        d = _require_dict(data, ctx)
        raw_extra = d.get("extra") or []
        if not isinstance(raw_extra, list):
            raise _ctx(ctx, "field 'extra' must be a list")
        return cls(
            type=_req_str(d, "type", ctx),
            id=_req_str(d, "id", ctx),
            name=_req_str(d, "name", ctx),
            extra=[CatalogExtra.from_dict(e, ctx) for e in raw_extra],
            extra_supported=_str_list(d, "extraSupported", ctx),
            unknown=_split(d, {"type", "id", "name", "extra",
                               "extraSupported"}),
        )

    def to_dict(self) -> dict:
        return {**_clean({
            "type": self.type, "id": self.id, "name": self.name,
            "extra": [e.to_dict() for e in self.extra],
            "extraSupported": self.extra_supported,
        }), **self.unknown}

    @property
    def extra_names(self) -> list[str]:
        names = [e.name for e in self.extra]
        return names + [n for n in self.extra_supported if n not in names]


@dataclass
class Resource:
    """A resource the addon serves; may be scoped to types/id prefixes.

    Serializes as a plain string (``"stream"``) when unscoped, which
    is the canonical manifest form, or as an object when scoped.
    """
    name: str
    types: list[str] = field(default_factory=list)
    id_prefixes: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data, ctx: str = "resource") -> "Resource":
        if isinstance(data, str):
            if not data.strip():
                raise _ctx(ctx, "resource name must not be empty")
            return cls(name=data)
        d = _require_dict(data, ctx)
        return cls(
            name=_req_str(d, "name", ctx),
            types=_str_list(d, "types", ctx),
            id_prefixes=_str_list(d, "idPrefixes", ctx),
        )

    def to_dict(self):
        if not self.types and not self.id_prefixes:
            return self.name
        return _clean({"name": self.name, "types": self.types,
                       "idPrefixes": self.id_prefixes})

    def matches(self, type: str | None = None,
                id: str | None = None) -> bool:
        if type is not None and self.types and type not in self.types:
            return False
        if id is not None and self.id_prefixes and not any(
                id.startswith(p) for p in self.id_prefixes):
            return False
        return True


@dataclass
class Manifest:
    """Addon identity + what it can serve.  Served at /manifest.json."""
    id: str
    version: str
    name: str
    description: str = ""
    resources: list[Resource] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    catalogs: list[Catalog] = field(default_factory=list)
    id_prefixes: list[str] = field(default_factory=list)
    behavior_hints: dict = field(default_factory=dict)
    logo: str | None = None
    background: str | None = None
    contact_email: str | None = None
    unknown: dict = field(default_factory=dict)

    def __post_init__(self):
        # Accept "stream" / {...} / Resource interchangeably.
        self.resources = [r if isinstance(r, Resource)
                          else Resource.from_dict(r)
                          for r in self.resources]
        self.catalogs = [c if isinstance(c, Catalog)
                         else Catalog.from_dict(c) for c in self.catalogs]

    @classmethod
    def from_dict(cls, data, ctx: str = "manifest") -> "Manifest":
        d = _require_dict(data, ctx)
        raw_res = d.get("resources") or []
        raw_cat = d.get("catalogs") or []
        if not isinstance(raw_res, list):
            raise _ctx(ctx, "field 'resources' must be a list")
        if not isinstance(raw_cat, list):
            raise _ctx(ctx, "field 'catalogs' must be a list")
        return cls(
            id=_req_str(d, "id", ctx),
            version=_req_str(d, "version", ctx),
            name=_req_str(d, "name", ctx),
            description=_opt_str(d, "description", ctx) or "",
            resources=[Resource.from_dict(r, ctx) for r in raw_res],
            types=_str_list(d, "types", ctx),
            catalogs=[Catalog.from_dict(c, ctx) for c in raw_cat],
            id_prefixes=_str_list(d, "idPrefixes", ctx),
            behavior_hints=_opt_dict(d, "behaviorHints", ctx),
            logo=_opt_str(d, "logo", ctx),
            background=_opt_str(d, "background", ctx),
            contact_email=_opt_str(d, "contactEmail", ctx),
            unknown=_split(d, {"id", "version", "name", "description",
                               "resources", "types", "catalogs",
                               "idPrefixes", "behaviorHints", "logo",
                               "background", "contactEmail"}),
        )

    def to_dict(self) -> dict:
        return {**_clean({
            "id": self.id, "version": self.version, "name": self.name,
            "description": self.description or None,
            "resources": [r.to_dict() for r in self.resources],
            "types": self.types,
            "catalogs": [c.to_dict() for c in self.catalogs],
            "idPrefixes": self.id_prefixes,
            "behaviorHints": self.behavior_hints,
            "logo": self.logo, "background": self.background,
            "contactEmail": self.contact_email,
        }), **self.unknown}

    @property
    def resource_names(self) -> list[str]:
        return [r.name for r in self.resources]

    def supports(self, resource: str, type: str | None = None,
                 id: str | None = None) -> bool:
        """True if this addon should be asked for `resource`.

        Falls back to the manifest-level ``types``/``idPrefixes``
        when the resource entry itself is unscoped.
        """
        for r in self.resources:
            if r.name != resource:
                continue
            if not r.matches(type, id):
                continue
            if type is not None and not r.types and self.types \
                    and type not in self.types:
                continue
            if id is not None and not r.id_prefixes \
                    and self.id_prefixes and resource != "catalog" \
                    and not any(id.startswith(p)
                                for p in self.id_prefixes):
                continue
            return True
        return False

    def catalog(self, type: str, id: str) -> Catalog | None:
        for c in self.catalogs:
            if c.type == type and c.id == id:
                return c
        return None


@dataclass
class Video:
    """One episode inside a series Meta (id is what stream is asked for)."""
    id: str
    title: str = ""
    season: int | None = None
    episode: int | None = None
    released: str | None = None
    thumbnail: str | None = None
    overview: str | None = None
    unknown: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data, ctx: str = "video") -> "Video":
        d = _require_dict(data, ctx)
        return cls(
            id=_req_str(d, "id", ctx),
            title=_opt_str(d, "title", ctx) or "",
            season=_opt_int(d, "season", ctx),
            episode=_opt_int(d, "episode", ctx),
            released=_opt_str(d, "released", ctx),
            thumbnail=_opt_str(d, "thumbnail", ctx),
            overview=_opt_str(d, "overview", ctx),
            unknown=_split(d, {"id", "title", "season", "episode",
                               "released", "thumbnail", "overview"}),
        )

    def to_dict(self) -> dict:
        return {**_clean({
            "id": self.id, "title": self.title or None,
            "season": self.season, "episode": self.episode,
            "released": self.released, "thumbnail": self.thumbnail,
            "overview": self.overview,
        }), **self.unknown}


@dataclass
class Meta:
    """Catalog entry / detail page.  Catalogs return Meta previews
    (same shape, fewer fields filled); /meta returns the full Meta."""
    id: str
    type: str
    name: str
    poster: str | None = None
    poster_shape: str | None = None  # poster | landscape | square
    background: str | None = None
    logo: str | None = None
    description: str | None = None
    release_info: str | None = None  # "1968" or "2008-2013"
    runtime: str | None = None       # "96 min"
    genres: list[str] = field(default_factory=list)
    cast: list[str] = field(default_factory=list)
    director: list[str] = field(default_factory=list)
    imdb_rating: float | None = None
    videos: list[Video] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    behavior_hints: dict = field(default_factory=dict)
    imdb_id: str | None = None
    unknown: dict = field(default_factory=dict)

    def __post_init__(self):
        self.videos = [v if isinstance(v, Video) else Video.from_dict(v)
                       for v in self.videos]

    @classmethod
    def from_dict(cls, data, ctx: str = "meta") -> "Meta":
        d = _require_dict(data, ctx)
        raw_videos = d.get("videos") or []
        if not isinstance(raw_videos, list):
            raise _ctx(ctx, "field 'videos' must be a list")
        raw_links = d.get("links") or []
        if not isinstance(raw_links, list) or not all(
                isinstance(x, dict) for x in raw_links):
            raise _ctx(ctx, "field 'links' must be a list of objects")
        # Older addons send "year" instead of "releaseInfo".
        release = _opt_str(d, "releaseInfo", ctx)
        if release is None and d.get("year") is not None:
            release = str(d["year"])
        return cls(
            id=_req_str(d, "id", ctx),
            type=_req_str(d, "type", ctx),
            name=_req_str(d, "name", ctx),
            poster=_opt_str(d, "poster", ctx),
            poster_shape=_opt_str(d, "posterShape", ctx),
            background=_opt_str(d, "background", ctx),
            logo=_opt_str(d, "logo", ctx),
            description=_opt_str(d, "description", ctx),
            release_info=release,
            runtime=_opt_str(d, "runtime", ctx),
            genres=_str_list(d, "genres", ctx) or _str_list(d, "genre", ctx),
            cast=_str_list(d, "cast", ctx),
            director=_str_list(d, "director", ctx),
            imdb_rating=_opt_float(d, "imdbRating", ctx),
            videos=[Video.from_dict(v, ctx) for v in raw_videos],
            links=[dict(x) for x in raw_links],
            behavior_hints=_opt_dict(d, "behaviorHints", ctx),
            imdb_id=_opt_str(d, "imdb_id", ctx),
            unknown=_split(d, {"id", "type", "name", "poster",
                               "posterShape", "background", "logo",
                               "description", "releaseInfo", "year",
                               "runtime", "genres", "genre", "cast",
                               "director", "imdbRating", "videos",
                               "links", "behaviorHints", "imdb_id"}),
        )

    def to_dict(self) -> dict:
        return {**_clean({
            "id": self.id, "type": self.type, "name": self.name,
            "poster": self.poster, "posterShape": self.poster_shape,
            "background": self.background, "logo": self.logo,
            "description": self.description,
            "releaseInfo": self.release_info, "runtime": self.runtime,
            "genres": self.genres, "cast": self.cast,
            "director": self.director, "imdbRating": self.imdb_rating,
            "videos": [v.to_dict() for v in self.videos],
            "links": self.links, "behaviorHints": self.behavior_hints,
            "imdb_id": self.imdb_id,
        }), **self.unknown}


MetaPreview = Meta  # catalog rows are previews of the same model


@dataclass
class Subtitle:
    id: str
    url: str
    lang: str  # ISO 639-1/2 code, e.g. "eng", "ind"
    unknown: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data, ctx: str = "subtitle") -> "Subtitle":
        d = _require_dict(data, ctx)
        return cls(
            id=_req_str(d, "id", ctx),
            url=_req_str(d, "url", ctx),
            lang=_req_str(d, "lang", ctx),
            unknown=_split(d, {"id", "url", "lang"}),
        )

    def to_dict(self) -> dict:
        return {"id": self.id, "url": self.url, "lang": self.lang,
                **self.unknown}


_INFO_HASH = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")


@dataclass
class Stream:
    """One playable source.  Exactly one source field is expected:
    ``url`` (direct HTTP), ``info_hash`` (torrent), ``yt_id``, or
    ``external_url``; validation requires at least one."""
    name: str | None = None        # short label, e.g. addon/quality
    title: str | None = None       # longer description lines
    description: str | None = None
    url: str | None = None
    info_hash: str | None = None
    file_idx: int | None = None
    sources: list[str] = field(default_factory=list)  # tracker:/dht:
    yt_id: str | None = None
    external_url: str | None = None
    subtitles: list[Subtitle] = field(default_factory=list)
    behavior_hints: dict = field(default_factory=dict)
    unknown: dict = field(default_factory=dict)

    def __post_init__(self):
        self.subtitles = [s if isinstance(s, Subtitle)
                          else Subtitle.from_dict(s)
                          for s in self.subtitles]
        self.validate()

    @classmethod
    def from_dict(cls, data, ctx: str = "stream") -> "Stream":
        d = _require_dict(data, ctx)
        raw_subs = d.get("subtitles") or []
        if not isinstance(raw_subs, list):
            raise _ctx(ctx, "field 'subtitles' must be a list")
        stream = cls(
            name=_opt_str(d, "name", ctx),
            title=_opt_str(d, "title", ctx),
            description=_opt_str(d, "description", ctx),
            url=_opt_str(d, "url", ctx),
            info_hash=_opt_str(d, "infoHash", ctx),
            file_idx=_opt_int(d, "fileIdx", ctx),
            sources=_str_list(d, "sources", ctx),
            yt_id=_opt_str(d, "ytId", ctx),
            external_url=_opt_str(d, "externalUrl", ctx),
            subtitles=[Subtitle.from_dict(s, ctx) for s in raw_subs],
            behavior_hints=_opt_dict(d, "behaviorHints", ctx),
            unknown=_split(d, {"name", "title", "description", "url",
                               "infoHash", "fileIdx", "sources", "ytId",
                               "externalUrl", "subtitles",
                               "behaviorHints"}),
        )
        stream.validate(ctx)
        return stream

    def validate(self, ctx: str = "stream") -> None:
        if not (self.url or self.info_hash or self.yt_id
                or self.external_url):
            raise _ctx(ctx, "stream has no source "
                            "(url/infoHash/ytId/externalUrl)")
        if self.info_hash and not _INFO_HASH.match(self.info_hash):
            raise _ctx(ctx, f"infoHash is not a 40/64-char hex hash: "
                            f"{self.info_hash!r}")
        if self.file_idx is not None and self.file_idx < 0:
            raise _ctx(ctx, "fileIdx must be >= 0")

    def to_dict(self) -> dict:
        self.validate()
        return {**_clean({
            "name": self.name, "title": self.title,
            "description": self.description, "url": self.url,
            "infoHash": self.info_hash, "fileIdx": self.file_idx,
            "sources": self.sources, "ytId": self.yt_id,
            "externalUrl": self.external_url,
            "subtitles": [s.to_dict() for s in self.subtitles],
            "behaviorHints": self.behavior_hints,
        }), **self.unknown}

    @property
    def kind(self) -> str:
        if self.info_hash:
            return "torrent"
        if self.url:
            return "url"
        if self.yt_id:
            return "youtube"
        return "external"

    @property
    def magnet_uri(self) -> str | None:
        """Magnet link for torrent streams (trackers from sources)."""
        if not self.info_hash:
            return None
        parts = [f"magnet:?xt=urn:btih:{self.info_hash.lower()}"]
        for src in self.sources:
            if src.startswith("tracker:"):
                parts.append("tr=" + urllib.parse.quote(
                    src[len("tracker:"):], safe=""))
        return "&".join(parts)


# ------------------------------------------------------------------ client
def _segment(value) -> str:
    # ':' stays literal: episode ids look like tt0903747:1:1.
    return urllib.parse.quote(str(value), safe=":")


def _extra_segment(extra: Mapping | None) -> str:
    if not extra:
        return ""
    pairs = [(str(k), str(v)) for k, v in extra.items()
             if v is not None and v != ""]
    if not pairs:
        return ""
    return "/" + urllib.parse.urlencode(pairs,
                                         quote_via=urllib.parse.quote)


class AddonClient:
    """HTTP JSON client for one addon.

    ``base_url`` may be the addon root (``https://host/addon``) or
    its manifest URL (``https://host/addon/manifest.json``); the
    ``torra://`` install form is accepted too.  Every response is
    size-capped, JSON-parsed, and validated into models; failures
    raise an :class:`AddonError` subclass, never a bare urllib error.
    """

    def __init__(self, base_url: str, timeout: float = 10.0,
                 user_agent: str = "Torra/0.1 (addon-client)",
                 max_bytes: int = 10 * 1024 * 1024):
        url = base_url.strip()
        if url.startswith("torra://"):
            url = "https://" + url[len("torra://"):]
        if url.endswith("/manifest.json"):
            url = url[:-len("/manifest.json")]
        url = url.rstrip("/")
        scheme = urllib.parse.urlsplit(url).scheme
        if scheme not in ("http", "https") or "://" not in url:
            raise ValueError(f"addon URL must be http(s): {base_url!r}")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.base_url = url
        self.timeout = timeout
        self.user_agent = user_agent
        self.max_bytes = max_bytes
        self._manifest: Manifest | None = None

    @property
    def manifest_url(self) -> str:
        return self.base_url + "/manifest.json"

    @property
    def transport_url(self) -> str:
        """Install link form: torra://host/.../manifest.json."""
        return "torra://" + self.manifest_url.split("://", 1)[1]

    def _get_json(self, path: str, timeout: float | None = None) -> dict:
        url = self.base_url + path
        req = urllib.request.Request(url, headers={
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        })
        # Loopback addons are reached directly: urllib would otherwise
        # route 127.0.0.1 through http_proxy / the Windows registry
        # proxy unless NO_PROXY happens to list it.
        host = urllib.parse.urlsplit(url).hostname or ""
        if host in ("127.0.0.1", "::1", "localhost"):
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}))
            open_url = opener.open
        else:
            open_url = urllib.request.urlopen
        try:
            with open_url(
                    req, timeout=timeout or self.timeout) as resp:
                body = resp.read(self.max_bytes + 1)
        except urllib.error.HTTPError as e:
            snippet = ""
            try:
                snippet = e.read(4096).decode("utf-8", "replace")
            except Exception:
                pass
            finally:
                e.close()  # release the socket now, not at GC time
            raise AddonHTTPError(e.code, url, snippet.strip()) from e
        except (TimeoutError, socket.timeout) as e:
            raise AddonTimeoutError(f"timeout fetching {url}") from e
        except ConnectionError as e:
            # Raw reset/abort while reading (WinError 10053/10054 on
            # Windows) is not wrapped in URLError by urllib.
            raise AddonConnectionError(
                f"cannot reach {url}: {e}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise AddonTimeoutError(
                    f"timeout fetching {url}") from e
            raise AddonConnectionError(
                f"cannot reach {url}: {e.reason}") from e
        if len(body) > self.max_bytes:
            raise AddonProtocolError(
                f"{url}: response exceeds {self.max_bytes} bytes")
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise AddonProtocolError(
                f"{url}: response is not valid JSON ({e})") from e
        if not isinstance(data, dict):
            raise AddonProtocolError(
                f"{url}: expected JSON object, got "
                f"{type(data).__name__}")
        return data

    def _get_list(self, path: str, key: str, model, ctx: str,
                  timeout: float | None = None) -> list:
        data = self._get_json(path, timeout)
        items = data.get(key)
        if not isinstance(items, list):
            raise AddonProtocolError(
                f"{self.base_url}{path}: missing list field {key!r}")
        return [model.from_dict(item, f"{ctx}[{i}]")
                for i, item in enumerate(items)]

    def manifest(self, timeout: float | None = None,
                 refresh: bool = False) -> Manifest:
        if self._manifest is None or refresh:
            data = self._get_json("/manifest.json", timeout)
            self._manifest = Manifest.from_dict(data)
        return self._manifest

    def supports(self, resource: str, type: str | None = None,
                 id: str | None = None) -> bool:
        return self.manifest().supports(resource, type, id)

    def catalog(self, type: str, id: str, extra: Mapping | None = None,
                timeout: float | None = None) -> list[Meta]:
        path = (f"/catalog/{_segment(type)}/{_segment(id)}"
                f"{_extra_segment(extra)}.json")
        return self._get_list(path, "metas", Meta, "catalog", timeout)

    def meta(self, type: str, id: str,
             timeout: float | None = None) -> Meta:
        path = f"/meta/{_segment(type)}/{_segment(id)}.json"
        data = self._get_json(path, timeout)
        if not isinstance(data.get("meta"), dict):
            raise AddonProtocolError(
                f"{self.base_url}{path}: missing object field 'meta'")
        return Meta.from_dict(data["meta"])

    def streams(self, type: str, id: str,
                timeout: float | None = None) -> list[Stream]:
        path = f"/stream/{_segment(type)}/{_segment(id)}.json"
        return self._get_list(path, "streams", Stream, "stream", timeout)

    def subtitles(self, type: str, id: str,
                  extra: Mapping | None = None,
                  timeout: float | None = None) -> list[Subtitle]:
        path = (f"/subtitles/{_segment(type)}/{_segment(id)}"
                f"{_extra_segment(extra)}.json")
        return self._get_list(path, "subtitles", Subtitle,
                              "subtitles", timeout)


# ------------------------------------------------------------------ server
CatalogHandler = Callable[[dict], Iterable]
MetaHandler = Callable[[str, str], object]
StreamHandler = Callable[[str, str], Iterable]
SubtitlesHandler = Callable[[str, str, dict], Iterable]


def _serialize(item) -> dict:
    if isinstance(item, dict):
        return item
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise TypeError(f"handler returned unserializable {type(item).__name__}")


class AddonRouter:
    """Routes addon protocol paths to Python callables.

    Register handlers with the decorators (or constructor kwargs)::

        router = AddonRouter(manifest)

        @router.catalog("movie", "top")
        def top(extra):            # extra: dict[str, str]
            return [Meta(...), ...]

        @router.meta()
        def meta(type, id):        # return None -> 404
            ...

        @router.stream()
        def stream(type, id):
            return [Stream(info_hash=..., file_idx=0)]

        @router.subtitles()
        def subtitles(type, id, extra):
            return [Subtitle(...)]

    Handlers may return model objects or plain dicts.  Returning a
    dict that already contains the wrapper key (``metas``/``meta``/
    ``streams``/``subtitles``) passes it through untouched, which is
    how ``cacheMaxAge`` and friends are set.  ``handle()`` is pure
    (method, path) -> (status, dict) so it is testable without HTTP;
    :class:`AddonServer` exposes it over a socket.
    """

    def __init__(self, manifest: Manifest, *,
                 meta_handler: MetaHandler | None = None,
                 stream_handler: StreamHandler | None = None,
                 subtitles_handler: SubtitlesHandler | None = None):
        self.manifest = manifest
        self._catalogs: dict[tuple[str, str], CatalogHandler] = {}
        self._meta = meta_handler
        self._stream = stream_handler
        self._subtitles = subtitles_handler

    # -- registration -------------------------------------------------
    def add_catalog(self, type: str, id: str, fn: CatalogHandler):
        self._catalogs[(type, id)] = fn
        return fn

    def catalog(self, type: str, id: str):
        def deco(fn):
            return self.add_catalog(type, id, fn)
        return deco

    def meta(self):
        def deco(fn):
            self._meta = fn
            return fn
        return deco

    def stream(self):
        def deco(fn):
            self._stream = fn
            return fn
        return deco

    def subtitles(self):
        def deco(fn):
            self._subtitles = fn
            return fn
        return deco

    # -- dispatch -----------------------------------------------------
    def handle(self, method: str, path: str) -> tuple[int, dict]:
        if method.upper() not in ("GET", "HEAD"):
            return 405, {"error": "method not allowed"}
        raw = urllib.parse.urlsplit(path).path
        segments = [s for s in raw.split("/") if s != ""]
        if segments == ["manifest.json"]:
            return 200, self.manifest.to_dict()
        if len(segments) not in (3, 4) \
                or segments[0] not in RESOURCES \
                or not segments[-1].endswith(".json"):
            return 404, {"error": f"unknown addon route: {raw}"}
        resource = segments[0]
        type = urllib.parse.unquote(segments[1])
        if len(segments) == 3:
            id = urllib.parse.unquote(segments[2][:-len(".json")])
            extra: dict[str, str] = {}
        else:
            id = urllib.parse.unquote(segments[2])
            extra = dict(urllib.parse.parse_qsl(
                segments[3][:-len(".json")], keep_blank_values=True))
        if not type or not id:
            return 404, {"error": f"unknown addon route: {raw}"}
        try:
            if resource == "catalog":
                return self._catalog(type, id, extra)
            if resource == "meta":
                return self._meta_route(type, id)
            if resource == "stream":
                return self._list_route(
                    "streams", self._stream, (type, id))
            return self._list_route(
                "subtitles", self._subtitles, (type, id, extra))
        except Exception:
            # Never leak a traceback (or handler internals) to clients.
            return 500, {"error": "internal addon error"}

    def _catalog(self, type: str, id: str,
                 extra: dict) -> tuple[int, dict]:
        fn = self._catalogs.get((type, id))
        if fn is None:
            return 404, {"error": f"unknown catalog {type}/{id}"}
        return 200, self._wrap_list("metas", fn(extra))

    def _meta_route(self, type: str, id: str) -> tuple[int, dict]:
        if self._meta is None:
            return 404, {"error": "meta resource not served"}
        result = self._meta(type, id)
        if result is None:
            return 404, {"error": f"meta not found: {type}/{id}"}
        if isinstance(result, dict) and "meta" in result:
            return 200, result
        return 200, {"meta": _serialize(result)}

    def _list_route(self, key: str, fn, args) -> tuple[int, dict]:
        if fn is None:
            return 200, {key: []}  # unserved resource: empty, not error
        return 200, self._wrap_list(key, fn(*args))

    @staticmethod
    def _wrap_list(key: str, result) -> dict:
        if isinstance(result, dict) and key in result:
            return result
        return {key: [_serialize(item) for item in result]}


def make_handler(router: AddonRouter):
    """BaseHTTPRequestHandler subclass serving `router` as JSON."""
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Small JSON replies must not wait on Nagle + delayed ACK
        # (notably slow on Windows loopback).
        disable_nagle_algorithm = True

        def log_message(self, *args):  # keep stdout clean
            pass

        def do_GET(self):
            self._dispatch(head_only=False)

        def do_HEAD(self):
            self._dispatch(head_only=True)

        def do_POST(self):
            self._dispatch(head_only=False)

        def do_PUT(self):
            self._dispatch(head_only=False)

        def do_DELETE(self):
            self._dispatch(head_only=False)

        def do_PATCH(self):
            self._dispatch(head_only=False)

        def _dispatch(self, head_only: bool):
            status, payload = router.handle(self.command, self.path)
            body = json.dumps(payload).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                # Addons are consumed cross-origin by design.
                self.send_header("Access-Control-Allow-Origin", "*")
                if status == 405:
                    self.send_header("Allow", "GET, HEAD")
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)
            except ConnectionError:
                pass  # client went away (incl. WinError 10053 abort)

    return Handler


class AddonServer:
    """Serves an AddonRouter on 127.0.0.1 (ephemeral port by default)."""

    def __init__(self, router: AddonRouter, host: str = "127.0.0.1",
                 port: int = 0):
        self.router = router
        self._server = ThreadingHTTPServer((host, port),
                                           make_handler(router))
        # Daemon handler threads: server_close() must not block joining
        # a keep-alive handler whose client has already vanished.
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None
        self._serving = False
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def manifest_url(self) -> str:
        return self.url + "/manifest.json"

    def start(self) -> str:
        """Start in a background thread; returns the base URL.

        Idempotent while running. A stopped server cannot restart
        (its socket is closed), so that raises instead of hanging.
        """
        with self._lock:
            if self._stopped:
                raise RuntimeError("AddonServer already stopped")
            if self._thread is None and not self._serving:
                self._thread = threading.Thread(
                    target=self._serve, daemon=True)
                self._thread.start()
        return self.url

    def _serve(self) -> None:
        self._serving = True
        try:
            # Short poll: shutdown() latency is bounded by it, and
            # the 0.5s default made every stop() feel hung.
            self._server.serve_forever(poll_interval=0.05)
        finally:
            self._serving = False

    def serve_forever(self) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("AddonServer already stopped")
            if self._thread is not None or self._serving:
                raise RuntimeError("AddonServer already serving")
            self._serving = True
        try:
            self._server.serve_forever(poll_interval=0.05)
        finally:
            self._serving = False
            self._stopped = True
            self._server.server_close()

    def stop(self) -> None:
        """Stop serving; safe before start() and safe to repeat.

        shutdown() blocks forever if serve_forever never ran, so it
        is only called once a serve loop exists. The background
        thread is joined and verified dead before returning.
        """
        with self._lock:
            if self._stopped:
                return
            thread = self._thread
            if thread is not None or self._serving:
                self._server.shutdown()
            self._server.server_close()
            if thread is not None \
                    and thread is not threading.current_thread():
                thread.join(timeout=5)
                if thread.is_alive():
                    raise RuntimeError(
                        "AddonServer thread did not stop within 5s")
            self._stopped = True
