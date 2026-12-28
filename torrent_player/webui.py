"""Torra desktop web UI: a lightweight local catalog/player front end.

Stdlib only (``http.server``), inline HTML/CSS/JS, no framework and no
CDN. The UI talks to a *catalog* through a small duck-typed interface
injected by the caller, so the future catalog/addon layer can plug in
without this module knowing where metadata comes from:

    class MyCatalog:
        def catalog(self):            # required (or pass a list)
            return [{"id": "sintel", "title": "Sintel", ...}, ...]
        def search(self, query): ...          # optional
        def library(self): ...                # optional
        def continue_watching(self): ...      # optional
        def get(self, item_id): ...           # optional

Only ``catalog()`` is required: ``search``/``library``/
``continue_watching``/``get`` fall back to filtering the catalog
(search text, ``in_library`` flag, ``progress`` in 0..1, id lookup).
A plain list of item dicts (or a callable returning one) also works.
Items may be mappings or objects with matching attributes; unknown
fields are dropped before anything reaches HTML/JSON.

The adapter also speaks the ``torrent_player.catalog`` shapes, so a
``CatalogService`` can be injected as-is: ``browse()`` instead of
``catalog()``, and ``library``/``continue_watching`` as section
objects whose ``entries()`` wrap items with flags/progress.

Playback is a plain ``<video>`` element whose ``src`` is the stream
URL resolved per item. Inject the range bridge (any object with a
``url`` attribute, e.g. ``range_bridge.RangeBridge``), a callable
``stream_resolver(item_id) -> url``, or a fixed ``stream_url``
string (``{id}`` is substituted). Without a resolver the item's own
``stream_url`` field is used; if there is none the player page says
so instead of pointing the video element at a dead URL.

Run standalone with sample data:

    python3 -m torrent_player.webui [--host 127.0.0.1] [--port 8765]
"""
from __future__ import annotations

import argparse
import html
import json
import re
import threading
from collections.abc import Iterable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs, quote, unquote, urlparse

__all__ = [
    "Catalog",
    "SAMPLE_ITEMS",
    "SampleCatalog",
    "WebUIServer",
    "make_handler",
    "main",
]


# ---------------------------------------------------------------------------
# Catalog interface + sample data
# ---------------------------------------------------------------------------

class Catalog(Protocol):
    """The catalog interface the UI consumes (see module docstring).

    Only ``catalog`` is required in practice; the rest have fallbacks.
    """

    def catalog(self) -> Iterable[Mapping[str, Any]]:
        ...

    def search(self, query: str) -> Iterable[Mapping[str, Any]]:
        ...

    def library(self) -> Iterable[Mapping[str, Any]]:
        ...

    def continue_watching(self) -> Iterable[Mapping[str, Any]]:
        ...

    def get(self, item_id: str) -> Mapping[str, Any] | None:
        ...


# Open movies / public-domain titles, poster-less on purpose: the UI
# renders a generated gradient poster so nothing is fetched from a CDN.
SAMPLE_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "id": "sintel",
        "title": "Sintel",
        "type": "movie",
        "year": 2010,
        "genres": ["Fantasy", "Adventure"],
        "rating": 7.4,
        "runtime": 15,
        "overview": "Seorang gadis muda berkelana mencari naga yang "
                    "pernah ia selamatkan.",
        "in_library": True,
        "progress": 0.42,
    },
    {
        "id": "big-buck-bunny",
        "title": "Big Buck Bunny",
        "type": "movie",
        "year": 2008,
        "genres": ["Animation", "Comedy"],
        "rating": 6.9,
        "runtime": 10,
        "overview": "Kelinci raksasa yang baik hati membalas tiga "
                    "pengganggu hutan.",
        "in_library": True,
    },
    {
        "id": "tears-of-steel",
        "title": "Tears of Steel",
        "type": "movie",
        "year": 2012,
        "genres": ["Sci-Fi"],
        "rating": 6.6,
        "runtime": 12,
        "overview": "Empat puluh tahun setelah insiden di Amsterdam, "
                    "sekelompok ilmuwan mencoba mengubah masa lalu.",
        "progress": 0.78,
    },
    {
        "id": "elephants-dream",
        "title": "Elephants Dream",
        "type": "movie",
        "year": 2006,
        "genres": ["Animation", "Sci-Fi"],
        "rating": 6.5,
        "runtime": 11,
        "overview": "Dua penjelajah menyusuri mesin tak berujung "
                    "yang aneh dan hidup.",
    },
    {
        "id": "cosmos-laundromat",
        "title": "Cosmos Laundromat",
        "type": "movie",
        "year": 2015,
        "genres": ["Animation", "Drama"],
        "rating": 7.0,
        "runtime": 12,
        "overview": "Seorang pria putus asa ditawari hidup-hidup "
                    "alternatif oleh penjual misterius.",
        "in_library": True,
    },
    {
        "id": "night-of-the-living-dead",
        "title": "Night of the Living Dead",
        "type": "movie",
        "year": 1968,
        "genres": ["Horror"],
        "rating": 7.8,
        "runtime": 96,
        "overview": "Orang-orang asing berlindung di rumah pertanian "
                    "dari gerombolan mayat hidup.",
    },
)


def _field(raw: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(raw, Mapping):
            if name in raw and raw[name] is not None:
                return raw[name]
        elif hasattr(raw, name):
            value = getattr(raw, name)
            if value is not None:
                return value
    return default


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _runtime_minutes(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "item"


def _normalize_item(raw: Any, index: int = 0) -> dict[str, Any]:
    """Coerce a catalog entry into the fixed shape the UI/JSON expose."""
    nested = _field(raw, "item")
    if nested is not None and _field(nested, "id", "title", "name"):
        # Library/continue entry wrapping an item: normalize the item,
        # then overlay the entry's flags / progress.
        item = _normalize_item(nested, index)
        progress = _as_float(_field(raw, "progress"))
        if progress is None:
            position = _as_float(_field(raw, "position_seconds"))
            duration = _as_float(_field(raw, "duration_seconds"))
            if position is not None and duration:
                progress = position / duration
        if progress is not None:
            if progress > 1.0:
                progress = progress / 100.0
            item["progress"] = min(1.0, max(0.0, progress))
        if _field(raw, "watchlist") or _field(raw, "favorite"):
            item["in_library"] = True
        return item

    title = str(_field(raw, "title", "name", default="") or "").strip()
    if not title:
        title = "Tanpa judul"
    item_id = _field(raw, "id", "item_id")
    item_id = str(item_id).strip() if item_id else f"{_slug(title)}-{index}"

    kind = str(_field(raw, "type", "media_type", default="movie")
               or "movie").strip().lower()
    kind = {"film": "movie", "tv": "series", "show": "series"}.get(kind, kind)

    genres_raw = _field(raw, "genres", "genre", default=[])
    if isinstance(genres_raw, str):
        genres = [g.strip() for g in genres_raw.split(",") if g.strip()]
    elif isinstance(genres_raw, Iterable):
        genres = [str(g).strip() for g in genres_raw if str(g).strip()]
    else:
        genres = []

    progress = _as_float(_field(raw, "progress"))
    if progress is None:
        progress = 0.0
    elif progress > 1.0:  # tolerate percent (0..100)
        progress = progress / 100.0
    progress = min(1.0, max(0.0, progress))

    poster = _field(raw, "poster", "poster_url")
    stream_url = _field(raw, "stream_url", "stream")
    year = _as_int(_field(raw, "year"))
    if year is None:  # addon-style releaseInfo: "2010" / "2010-2012"
        match = re.search(r"\d{4}", str(
            _field(raw, "releaseInfo", "release_info", default="")))
        year = int(match.group()) if match else None
    return {
        "id": item_id,
        "title": title,
        "type": kind,
        "year": year,
        "poster": str(poster).strip() or None if poster else None,
        "overview": str(_field(raw, "overview", "description",
                                default="") or "").strip(),
        "genres": genres,
        "rating": _as_float(_field(raw, "rating", "imdbRating",
                                    "imdb_rating")),
        "runtime": _runtime_minutes(_field(raw, "runtime")),
        "stream_url": (str(stream_url).strip() or None
                       if stream_url else None),
        "imdb_id": _field(raw, "imdb_id", "imdbId") or (
            item_id.split(":")[0] if item_id.startswith("tt") else None),
        "in_library": bool(_field(raw, "in_library", "library",
                                   default=False)),
        "progress": progress,
    }


def _normalize_items(raw_items: Any) -> list[dict[str, Any]]:
    if raw_items is None:
        return []
    if isinstance(raw_items, Mapping):  # {"items": [...]} envelope
        raw_items = raw_items.get("items", [])
    return [_normalize_item(raw, i) for i, raw in enumerate(raw_items)]


def _filter_items(items: list[dict[str, Any]],
                  query: str) -> list[dict[str, Any]]:
    needle = query.strip().lower()
    if not needle:
        return list(items)
    out = []
    for item in items:
        haystack = " ".join([
            item["title"], item["type"], item["overview"],
            " ".join(item["genres"]),
            str(item["year"] or ""),
        ]).lower()
        if needle in haystack:
            out.append(item)
    return out


class SampleCatalog:
    """Default catalog: bundled sample data, full interface."""

    def __init__(self, items: Iterable[Mapping[str, Any]] = SAMPLE_ITEMS):
        self._items = _normalize_items(list(items))

    def catalog(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._items]

    def search(self, query: str) -> list[dict[str, Any]]:
        return _filter_items(self.catalog(), query)

    def library(self) -> list[dict[str, Any]]:
        return [item for item in self.catalog() if item["in_library"]]

    def continue_watching(self) -> list[dict[str, Any]]:
        return [item for item in self.catalog()
                if 0.0 < item["progress"] < 1.0]

    def get(self, item_id: str) -> dict[str, Any] | None:
        for item in self._items:
            if item["id"] == item_id:
                return dict(item)
        return None


class _CatalogAdapter:
    """Duck-typing shim: any catalog-ish source -> normalized lists."""

    def __init__(self, source: Any):
        self._source = SampleCatalog() if source is None else source

    def _method(self, *names: str) -> Callable[..., Any] | None:
        if isinstance(self._source, (Mapping, list, tuple)):
            return None
        for name in names:
            method = getattr(self._source, name, None)
            if callable(method):
                return method
        return None

    def _section(self, *names: str) -> list[dict[str, Any]] | None:
        """A library/continue section: method, section object with
        ``entries()``/``items()``, or a plain iterable attribute."""
        if isinstance(self._source, (Mapping, list, tuple)):
            return None
        for name in names:
            section = getattr(self._source, name, None)
            if section is None:
                continue
            if callable(section):
                return _normalize_items(section())
            for accessor in ("entries", "items"):
                method = getattr(section, accessor, None)
                if callable(method):
                    return _normalize_items(method())
            if isinstance(section, Iterable):
                return _normalize_items(section)
        return None

    def catalog(self) -> list[dict[str, Any]]:
        method = self._method("catalog", "browse", "list_items",
                              "items", "all_items")
        if method is not None:
            return _normalize_items(method())
        if callable(self._source):
            return _normalize_items(self._source())
        return _normalize_items(self._source)

    def search(self, query: str) -> list[dict[str, Any]]:
        if not query.strip():
            return self.catalog()
        method = self._method("search")
        if method is not None:
            return _normalize_items(method(query))
        return _filter_items(self.catalog(), query)

    def library(self) -> list[dict[str, Any]]:
        items = self._section("library", "list_library")
        if items is not None:
            for item in items:
                item["in_library"] = True
            return items
        return [item for item in self.catalog() if item["in_library"]]

    def continue_watching(self) -> list[dict[str, Any]]:
        items = self._section("continue_watching", "continue_items",
                              "continue_list")
        if items is not None:
            return items
        return [item for item in self.catalog()
                if 0.0 < item["progress"] < 1.0]

    def errors(self) -> list[dict[str, Any]]:
        """Source failures from the last catalog call (offline addon)."""
        raw = getattr(self._source, "last_errors", None)
        return list(raw) if isinstance(raw, list) else []

    def get(self, item_id: str,
            type: str | None = None) -> dict[str, Any] | None:
        method = self._method("get", "get_item", "detail")
        if method is not None:
            try:
                raw = method(item_id, type)
            except TypeError:
                raw = method(item_id)
            if raw is None:
                return None
            item = _normalize_item(raw)
            videos = _field(raw, "videos")
            if isinstance(videos, list):
                item["videos"] = videos
            return item
        # Catalog first, then library/continue (an item may live only
        # there, e.g. removed from the catalog source since saving).
        for items in (self.catalog(), self.library(),
                      self.continue_watching()):
            for item in items:
                if item["id"] == item_id:
                    return item
        return None


def _resolve_stream(resolver: Any,
                    item: Mapping[str, Any]) -> str | None:
    """Stream URL for an item from the injected resolver/bridge."""
    url: Any = None
    if resolver is None:
        url = None
    elif isinstance(resolver, str):
        url = resolver.replace("{id}", quote(str(item["id"]), safe=""))
    elif isinstance(resolver, Mapping):
        url = resolver.get(item["id"])
    elif callable(resolver):
        url = resolver(item["id"])
    else:  # range bridge or similar: object with a ``url`` attribute
        url = getattr(resolver, "url", None)
    if url:
        return str(url)
    own = item.get("stream_url")
    return str(own) if own else None


# ---------------------------------------------------------------------------
# HTML rendering (inline CSS/JS, dark, responsive, no external assets)
# ---------------------------------------------------------------------------

_CSS = """
:root{color-scheme:dark;--bg:#0b0e14;--surface:#151a24;--surface2:#1c2331;
--text:#e8ecf3;--muted:#9aa7ba;--border:#263042;--accent:#7c5cff;
--accent-text:#fff;--radius:14px}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:inherit;text-decoration:none}
a:focus-visible,button:focus-visible,input:focus-visible{
outline:2px solid var(--accent);outline-offset:2px}
.container{max-width:1200px;margin:0 auto;padding:0 24px 48px}
header{position:sticky;top:0;z-index:10;background:rgba(11,14,20,.92);
backdrop-filter:blur(8px);border-bottom:1px solid var(--border)}
.header-inner{max-width:1200px;margin:0 auto;padding:12px 24px;
display:flex;align-items:center;gap:20px;flex-wrap:wrap}
.brand{font-size:24px;font-weight:800;letter-spacing:.5px}
.brand span{color:var(--accent)}
nav{display:flex;gap:16px}
nav a{color:var(--muted);font-weight:600}
nav a:hover{color:var(--text)}
#search-form{display:flex;gap:8px;margin-left:auto;flex:0 1 360px}
#search-input{flex:1;min-width:0;background:var(--surface);
border:1px solid var(--border);border-radius:10px;color:var(--text);
padding:9px 12px;font:inherit}
#search-form button,.button{background:var(--accent);
color:var(--accent-text);border:0;border-radius:10px;padding:9px 18px;
font:inherit;font-weight:700;cursor:pointer;display:inline-block}
#search-form button:hover,.button:hover{filter:brightness(1.12)}
h1{font-size:30px;margin:28px 0 4px}
h2{font-size:20px;margin:32px 0 14px}
.subtitle,.meta{color:var(--muted)}
.meta{font-size:14px}
.grid{display:grid;gap:18px;
grid-template-columns:repeat(auto-fill,minmax(160px,1fr))}
.row{display:grid;gap:18px;grid-auto-flow:column;
grid-auto-columns:minmax(150px,180px);overflow-x:auto;padding-bottom:8px}
.card{background:var(--surface);border:1px solid var(--border);
border-radius:var(--radius);overflow:hidden;display:block;
transition:transform .15s ease,border-color .15s ease}
.card:hover{transform:translateY(-3px);border-color:var(--accent)}
.poster{aspect-ratio:2/3;width:100%;object-fit:cover;display:block;
background:var(--surface2)}
.poster-placeholder{display:flex;align-items:center;justify-content:center;
font-size:56px;font-weight:800;color:rgba(255,255,255,.85)}
.card-body{padding:12px 14px 14px}
.card-title{font-weight:700;margin:0 0 2px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.progress{height:5px;background:var(--surface2);border-radius:3px;
margin-top:10px;overflow:hidden}
.progress>div{height:100%;background:var(--accent)}
.detail{display:grid;grid-template-columns:240px 1fr;gap:28px;
margin-top:24px;align-items:start}
.detail .poster{border-radius:var(--radius);border:1px solid var(--border)}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.chip{border:1px solid var(--border);border-radius:999px;
padding:2px 12px;font-size:13px;color:var(--muted)}
.back{color:var(--muted);font-weight:600;display:inline-block;
margin-top:24px}
.back:hover{color:var(--text)}
video{width:100%;aspect-ratio:16/9;background:#000;display:block;
border-radius:var(--radius);margin-top:16px}
.notice{background:var(--surface);border:1px solid var(--border);
border-radius:10px;padding:12px 16px;color:var(--muted)}
.empty{color:var(--muted);padding:24px 0}
.streams{list-style:none;padding:0;margin:16px 0;display:grid;gap:10px}
.stream{display:flex;gap:14px;align-items:center;flex-wrap:wrap;
background:var(--surface);border:1px solid var(--border);
border-radius:12px;padding:12px 16px}
.stream .grow{flex:1;min-width:200px}
.stream .title{font-weight:600;word-break:break-word}
.episodes{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.episodes a{border:1px solid var(--border);border-radius:8px;
padding:4px 10px;color:var(--muted);font-weight:600}
.episodes a:hover,.episodes a.active{color:var(--text);
border-color:var(--accent)}
.player-wrap{margin-top:20px}
.player-status{display:flex;align-items:center;gap:10px;
color:var(--muted);margin:10px 0 0}
.spinner{width:18px;height:18px;flex:none;border-radius:50%;
border:3px solid var(--border);border-top-color:var(--accent);
animation:torra-spin .8s linear infinite}
.spinner[hidden]{display:none}
@keyframes torra-spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.spinner{animation:none}}
.player-tools{margin-top:10px}
footer{border-top:1px solid var(--border);color:var(--muted);
font-size:13px;padding:18px 24px;text-align:center}
@media (max-width:640px){
 .container,.header-inner{padding-left:16px;padding-right:16px}
 #search-form{order:3;flex-basis:100%;margin-left:0}
 .grid{grid-template-columns:repeat(auto-fill,minmax(120px,1fr))}
 .detail{grid-template-columns:1fr}
 .detail .poster{max-width:220px}
 h1{font-size:24px}}
@media (prefers-reduced-motion:reduce){.card{transition:none}}
""".strip()

_JS = """
(function () {
  var form = document.getElementById("search-form");
  var input = document.getElementById("search-input");
  var grid = document.getElementById("catalog-grid");
  if (!form || !input || !grid) return;
  var count = document.getElementById("result-count");
  var heading = document.getElementById("page-heading");
  var sections = document.querySelectorAll("[data-home-section]");
  var seq = 0, timer = null;

  function hue(text) {
    var h = 0;
    for (var i = 0; i < text.length; i++) h = (h + text.charCodeAt(i)) % 360;
    return h;
  }
  function meta(item) {
    var parts = [];
    if (item.year) parts.push(item.year);
    parts.push(item.type === "series" ? "Serial" : "Film");
    if (item.rating) parts.push("\\u2605 " + Number(item.rating).toFixed(1));
    return parts.join(" \\u00b7 ");
  }
  function card(item) {
    var a = document.createElement("a");
    a.className = "card";
    a.href = "/item/" + encodeURIComponent(item.id) +
      "?type=" + encodeURIComponent(item.type || "movie");
    if (item.poster) {
      var img = document.createElement("img");
      img.className = "poster"; img.src = item.poster;
      img.alt = ""; img.loading = "lazy";
      a.appendChild(img);
    } else {
      var ph = document.createElement("div");
      var h = hue(String(item.id) + item.title);
      ph.className = "poster poster-placeholder";
      ph.setAttribute("aria-hidden", "true");
      ph.style.background = "linear-gradient(150deg,hsl(" + h +
        ",55%,32%),hsl(" + ((h + 60) % 360) + ",55%,16%))";
      ph.textContent = (item.title || "?").charAt(0).toUpperCase();
      a.appendChild(ph);
    }
    var body = document.createElement("div");
    body.className = "card-body";
    var title = document.createElement("p");
    title.className = "card-title"; title.textContent = item.title;
    var m = document.createElement("p");
    m.className = "meta"; m.textContent = meta(item);
    body.appendChild(title); body.appendChild(m);
    if (item.progress > 0) {
      var bar = document.createElement("div");
      bar.className = "progress";
      var fill = document.createElement("div");
      fill.style.width = Math.round(item.progress * 100) + "%";
      bar.appendChild(fill); body.appendChild(bar);
    }
    a.appendChild(body);
    return a;
  }
  function render(items, query) {
    grid.replaceChildren.apply(grid, items.map(card));
    if (!items.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "Tidak ada hasil untuk pencarian ini.";
      grid.appendChild(empty);
    }
    if (count) count.textContent = items.length + " judul";
    if (heading) heading.textContent = query
      ? "Hasil pencarian \\u201c" + query + "\\u201d" : "Katalog";
    sections.forEach(function (s) { s.hidden = Boolean(query); });
  }
  function run(query) {
    var mine = ++seq;
    var url = query ? "/api/search?q=" + encodeURIComponent(query)
                    : "/api/catalog";
    fetch(url).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.json();
    }).then(function (data) {
      if (mine !== seq) return;
      render(data.items || [], query);
      history.replaceState(null, "",
        query ? "/?q=" + encodeURIComponent(query) : "/");
    }).catch(function () {
      if (mine === seq && count)
        count.textContent = "Gagal memuat katalog.";
    });
  }
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    run(input.value.trim());
  });
  input.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(function () { run(input.value.trim()); }, 250);
  });
})();
""".strip()

_PLAYER_JS = """
(function () {
  var video = document.querySelector("video[data-item-id]");
  if (!video || !video.getAttribute("src")) return;
  var status = document.getElementById("player-status-text");
  var spinner = document.getElementById("player-spinner");
  function setStatus(text, busy) {
    if (status) status.textContent = text;
    if (spinner) spinner.hidden = !busy;
  }
  setStatus("Buffering\u2026", true);
  video.addEventListener("waiting", function () {
    setStatus("Buffering\u2026", true); });
  video.addEventListener("playing", function () {
    setStatus("Memutar", false); });
  video.addEventListener("error", function () {
    setStatus("Video tidak bisa diputar di player tertanam " +
      "(formatnya mungkin tidak didukung browser). " +
      "Ganti player ke mpv di Pengaturan bila perlu.", false);
  }, true);
  var key = "torra-progress-" + video.dataset.itemId;
  var last = -1;
  try {
    video.addEventListener("loadedmetadata", function () {
      var saved = parseFloat(localStorage.getItem(key) || "0");
      if (saved > 5 && saved < video.duration - 5)
        video.currentTime = saved;
    });
    video.addEventListener("timeupdate", function () {
      var now = Math.floor(video.currentTime);
      if (now !== last && now > 0) {
        last = now;
        localStorage.setItem(key, String(now));
        if (now % 10 === 0) {
          fetch("/api/progress", {method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({item_id: video.dataset.itemId,
              position_seconds: now,
              duration_seconds: video.duration || null})})
            .catch(function () {});
        }
      }
    });
    video.addEventListener("ended", function () {
      localStorage.removeItem(key);
    });
  } catch (e) { /* localStorage unavailable: playback still works */ }
})();
""".strip()


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _poster_html(item: Mapping[str, Any]) -> str:
    if item.get("poster"):
        return (f'<img class="poster" src="{_esc(item["poster"])}" '
                f'alt="" loading="lazy">')
    hue = sum(f'{item["id"]}{item["title"]}'.encode("utf-8")) % 360
    initial = _esc((item["title"] or "?")[0].upper())
    return (
        f'<div class="poster poster-placeholder" aria-hidden="true" '
        f'style="background:linear-gradient(150deg,'
        f'hsl({hue},55%,32%),hsl({(hue + 60) % 360},55%,16%))">'
        f'{initial}</div>')


def _meta_text(item: Mapping[str, Any]) -> str:
    parts = []
    if item.get("year"):
        parts.append(str(item["year"]))
    parts.append("Serial" if item.get("type") == "series" else "Film")
    if item.get("rating"):
        parts.append(f'★ {item["rating"]:.1f}')
    if item.get("runtime"):
        parts.append(f'{item["runtime"]} mnt')
    return " · ".join(parts)


def _card_html(item: Mapping[str, Any]) -> str:
    progress = ""
    if item.get("progress"):
        pct = round(item["progress"] * 100)
        progress = (f'<div class="progress" role="progressbar" '
                    f'aria-valuenow="{pct}" aria-valuemin="0" '
                    f'aria-valuemax="100"><div style="width:{pct}%">'
                    f'</div></div>')
    return (
        f'<a class="card" href="/item/{quote(item["id"], safe="")}'
        f'?type={quote(item.get("type") or "movie", safe="")}">'
        f'{_poster_html(item)}'
        f'<div class="card-body">'
        f'<p class="card-title">{_esc(item["title"])}</p>'
        f'<p class="meta">{_esc(_meta_text(item))}</p>'
        f'{progress}</div></a>')


def _grid_html(items: list[dict[str, Any]], empty: str) -> str:
    if not items:
        return f'<div id="catalog-grid"><p class="empty">{_esc(empty)}</p></div>'
    cards = "".join(_card_html(item) for item in items)
    return f'<div id="catalog-grid" class="grid">{cards}</div>'


def _page(title: str, body: str, query: str = "",
          script: str = _JS) -> bytes:
    document = f"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' height='100' rx='20' fill='%237c5cff'/%3E%3Ctext x='50' y='68' font-size='58' text-anchor='middle' fill='white' font-family='sans-serif' font-weight='bold'%3ET%3C/text%3E%3C/svg%3E">
<style>{_CSS}</style>
</head>
<body>
<header><div class="header-inner">
<a class="brand" href="/">Torra<span>.</span></a>
<nav>
<a href="/">Katalog</a>
<a href="/library">Library</a>
<a href="/continue">Lanjut Menonton</a>
<a href="/settings">Pengaturan</a>
</nav>
<form id="search-form" action="/" method="get" role="search">
<input id="search-input" name="q" type="search"
 placeholder="Cari film atau serial…" value="{_esc(query)}"
 aria-label="Cari judul">
<button type="submit">Cari</button>
</form>
</div></header>
<main class="container">
{body}
</main>
<footer>Torra — pemutar streaming lokal yang ringan</footer>
<script>{script}</script>
</body>
</html>"""
    return document.encode("utf-8")


def _home_page(catalog: _CatalogAdapter, query: str) -> bytes:
    if query:
        items = catalog.search(query)
        body = (
            f'<h1 id="page-heading">Hasil pencarian '
            f'&ldquo;{_esc(query)}&rdquo;</h1>'
            f'<p class="subtitle" id="result-count">{len(items)} judul</p>'
            + _grid_html(items, "Tidak ada hasil untuk pencarian ini."))
        return _page(f"Pencarian {query} · Torra", body, query=query)

    items = catalog.catalog()
    errors = catalog.errors()
    sections = [
        '<h1 id="page-heading">Katalog</h1>',
        f'<p class="subtitle" id="result-count">{len(items)} judul</p>',
    ]
    continue_items = catalog.continue_watching()
    if continue_items:
        cards = "".join(_card_html(item) for item in continue_items)
        sections.append(
            f'<section data-home-section><h2>Lanjut Menonton</h2>'
            f'<div class="row">{cards}</div></section>')
    library_items = catalog.library()
    if library_items:
        cards = "".join(_card_html(item) for item in library_items)
        sections.append(
            f'<section data-home-section><h2>Library</h2>'
            f'<div class="row">{cards}</div></section>')
    if errors and not items:
        names = ", ".join(str(e.get("addon") or "?") for e in errors)
        sections.append(
            f'<p class="notice">Katalog belum bisa dimuat: addon '
            f'{_esc(names)} tidak terjangkau (offline?). Periksa '
            f'koneksi lalu muat ulang halaman ini.</p>')
    elif errors:
        names = ", ".join(str(e.get("addon") or "?") for e in errors)
        sections.append(
            f'<p class="notice">Sebagian sumber tidak terjangkau: '
            f'{_esc(names)}. Judul di bawah dari addon yang online.</p>')
    sections.append(
        '<h2>Semua Judul</h2>'
        + _grid_html(items, "Katalog masih kosong."))
    return _page("Torra", "".join(sections))


def _list_page(title: str, items: list[dict[str, Any]],
               empty: str) -> bytes:
    body = (f'<h1 id="page-heading">{_esc(title)}</h1>'
            f'<p class="subtitle" id="result-count">'
            f'{len(items)} judul</p>'
            + _grid_html(items, empty))
    return _page(f"{title} · Torra", body)



_DETAIL_JS = """
(function () {
  var wrap = document.getElementById("player-wrap");
  var video = document.getElementById("torra-video");
  var status = document.getElementById("player-status-text");
  var spinner = document.getElementById("player-spinner");
  var buttons = document.querySelectorAll("[data-play-stream]");
  if (!wrap || !video || !buttons.length) return;
  var itemId = video.dataset.itemId;
  var key = "torra-progress-" + itemId;
  var last = -1, resumeAt = 0;
  try {
    resumeAt = parseFloat(localStorage.getItem(key) || "0") || 0;
  } catch (e) { resumeAt = 0; }
  if (!resumeAt && video.dataset.position)
    resumeAt = parseFloat(video.dataset.position) || 0;

  function setStatus(text, busy) {
    if (status) status.textContent = text;
    if (spinner) spinner.hidden = !busy;
  }
  function report(now) {
    fetch("/api/progress", {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({item_id: itemId,
        item: {id: itemId, type: video.dataset.itemType,
               title: video.dataset.itemTitle,
               poster: video.dataset.itemPoster || null},
        video_id: video.dataset.videoId || null,
        position_seconds: now,
        duration_seconds: video.duration || null})})
      .catch(function () {});
  }
  video.addEventListener("loadedmetadata", function () {
    if (resumeAt > 5 && resumeAt < video.duration - 5)
      video.currentTime = resumeAt;
  });
  video.addEventListener("waiting", function () {
    setStatus("Buffering\u2026", true);
  });
  video.addEventListener("playing", function () {
    setStatus("Memutar", false);
  });
  video.addEventListener("pause", function () {
    if (!video.ended) setStatus("Jeda", false);
  });
  video.addEventListener("ended", function () {
    setStatus("Selesai", false);
    try { localStorage.removeItem(key); } catch (e) {}
    report(Math.floor(video.duration || 0));
  });
  video.addEventListener("error", function () {
    if (!video.getAttribute("src")) return;
    setStatus("Video tidak bisa diputar di player tertanam " +
      "(formatnya mungkin tidak didukung browser). Coba sumber " +
      "lain, atau ganti player ke mpv di Pengaturan.", false);
  }, true);
  video.addEventListener("timeupdate", function () {
    var now = Math.floor(video.currentTime);
    if (now !== last && now > 0) {
      last = now;
      try { localStorage.setItem(key, String(now)); } catch (e) {}
      if (now % 10 === 0) report(now);
    }
  });
  var fs = document.getElementById("player-fullscreen");
  if (fs) fs.addEventListener("click", function () {
    if (video.requestFullscreen) video.requestFullscreen();
  });

  buttons.forEach(function (b) {
    b.addEventListener("click", function () {
      var stream;
      try { stream = JSON.parse(b.dataset.playStream); }
      catch (e) { return; }
      buttons.forEach(function (x) { x.disabled = true; });
      wrap.hidden = false;
      wrap.scrollIntoView({behavior: "smooth", block: "start"});
      video.pause();
      video.removeAttribute("src");
      video.load();
      setStatus("Menghubungkan ke peer\u2026", true);
      fetch("/api/play", {method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({stream: stream,
          item: {id: itemId, type: video.dataset.itemType,
                 title: video.dataset.itemTitle}})})
        .then(function (r) { return r.json().then(function (d) {
          if (!r.ok) throw new Error(d.error || "gagal memulai");
          return d; }); })
        .then(function (d) {
          buttons.forEach(function (x) { x.disabled = false; });
          if (d.player === "mpv") {
            setStatus("Memutar di mpv\u2026", false);
            return;
          }
          if (!d.stream_url) {
            setStatus("Sumber ini tidak bisa diputar di sini. " +
              "Coba sumber lain.", false);
            return;
          }
          (d.subtitles || []).forEach(function (url) {
            if (/\\.vtt($|\\?)/i.test(url)) {
              var track = document.createElement("track");
              track.kind = "subtitles"; track.src = url;
              video.appendChild(track);
            }
          });
          setStatus("Buffering\u2026", true);
          video.src = d.stream_url;
          var played = video.play();
          if (played && played.catch) played.catch(function () {
            setStatus("Tekan tombol play untuk mulai.", false);
          });
        })
        .catch(function (err) {
          buttons.forEach(function (x) { x.disabled = false; });
          setStatus("Gagal memutar: " + err.message, false);
        });
    });
  });
})();
""".strip()

def _stream_row_html(entry: Mapping[str, Any]) -> str:
    bits = []
    if entry.get("quality"):
        bits.append(str(entry["quality"]))
    if entry.get("seeds") is not None:
        bits.append(f'{entry["seeds"]} seeds')
    if entry.get("size"):
        bits.append(str(entry["size"]))
    if entry.get("addon"):
        bits.append(str(entry["addon"]))
    payload = _esc(json.dumps(entry.get("stream") or {},
                               ensure_ascii=False))
    title = str(entry.get("title") or entry.get("name") or "Stream")
    title = title.splitlines()[0] if title else "Stream"
    return (
        f'<li class="stream"><div class="grow">'
        f'<div class="title">{_esc(title)}</div>'
        f'<div class="meta">{_esc(" · ".join(bits))}</div></div>'
        f'<button type="button" class="button" '
        f'data-play-stream="{payload}">&#9654; Putar</button></li>')


def _detail_page(item: dict[str, Any],
                 streams: list[dict[str, Any]] | None = None,
                 stream_errors: list[dict[str, Any]] | None = None,
                 video_id: str | None = None) -> bytes:
    chips = "".join(f'<span class="chip">{_esc(g)}</span>'
                    for g in item["genres"])
    progress = ""
    if item["progress"]:
        pct = round(item["progress"] * 100)
        progress = (f'<p class="meta">Sudah ditonton {pct}%</p>'
                    f'<div class="progress"><div '
                    f'style="width:{pct}%"></div></div>')
    episodes = ""
    videos = item.get("videos") or []
    if videos:
        links = []
        for video in videos[:200]:
            vid = str(video.get("id") or "")
            if not vid:
                continue
            label = ""
            if video.get("season") is not None and \
                    video.get("episode") is not None:
                label = f'S{video["season"]}E{video["episode"]}'
            label = label or str(video.get("title") or vid)
            active = ' class="active"' if vid == video_id else ""
            links.append(
                f'<a{active} href="/item/{quote(item["id"], safe="")}'
                f'?type={quote(item.get("type") or "series", safe="")}'
                f'&video={quote(vid, safe="")}">{_esc(label)}</a>')
        if links:
            episodes = ('<h2>Episode</h2><div class="episodes">'
                        + "".join(links) + "</div>")
    if streams:
        rows = "".join(_stream_row_html(e) for e in streams)
        sources = (f'<h2>Sumber Torrent ({len(streams)})</h2>'
                   f'<ul class="streams">{rows}</ul>')
    elif stream_errors:
        names = ", ".join(str(e.get("addon") or "?")
                          for e in stream_errors)
        sources = (f'<h2>Sumber Torrent</h2>'
                   f'<p class="notice">Addon stream {_esc(names)} '
                   f'tidak terjangkau (offline?), jadi sumber belum '
                   f'bisa dicari. Periksa koneksi lalu muat ulang.</p>')
    elif videos and not video_id:
        sources = ('<h2>Sumber Torrent</h2>'
                   '<p class="notice">Pilih episode di atas untuk '
                   'mencari sumber torrent-nya.</p>')
    else:
        sources = ('<h2>Sumber Torrent</h2>'
                   '<p class="notice">Tidak ada sumber torrent '
                   'tersedia untuk judul ini dari addon yang '
                   'terpasang.</p>')
    body = f"""
<a class="back" href="/">&larr; Katalog</a>
<div class="detail">
{_poster_html(item)}
<div>
<h1>{_esc(item["title"])}</h1>
<p class="meta">{_esc(_meta_text(item))}</p>
<div class="chips">{chips}</div>
<p>{_esc(item["overview"] or "Belum ada sinopsis.")}</p>
{progress}
</div>
</div>
{episodes}
<section class="player-wrap" id="player-wrap" hidden>
<video id="torra-video" controls playsinline preload="auto"
 data-item-id="{_esc(item["id"])}"
 data-item-type="{_esc(item.get("type") or "movie")}"
 data-item-title="{_esc(item["title"])}"
 data-item-poster="{_esc(item.get("poster") or "")}"
 data-video-id="{_esc(video_id or "")}"
 data-position="{_esc(item.get("position_seconds") or "")}"
{f' poster="{_esc(item["poster"])}"' if item.get("poster") else ""}></video>
<p class="player-status" role="status">
<span class="spinner" id="player-spinner" hidden></span>
<span id="player-status-text"></span></p>
<p class="player-tools"><button type="button" class="button"
 id="player-fullscreen">Layar Penuh</button></p>
</section>
{sources}"""
    return _page(f'{item["title"]} · Torra', body, script=_DETAIL_JS)


def _player_page(item: dict[str, Any], stream_url: str | None) -> bytes:
    src = f' src="{_esc(stream_url)}"' if stream_url else ""
    poster = (f' poster="{_esc(item["poster"])}"'
              if item.get("poster") else "")
    notice = "" if stream_url else (
        '<p class="notice">Stream belum tersedia untuk judul ini. '
        'Hubungkan range bridge atau resolver stream untuk '
        'memutarnya.</p>')
    body = f"""
<a class="back" href="/item/{quote(item["id"], safe="")}">&larr; {_esc(item["title"])}</a>
<h1>{_esc(item["title"])}</h1>
<p class="meta">{_esc(_meta_text(item))}</p>
<video controls autoplay preload="auto" playsinline{src}{poster}
 data-item-id="{_esc(item["id"])}"></video>
<p class="player-status" role="status">
<span class="spinner" id="player-spinner" hidden></span>
<span id="player-status-text"></span></p>
{notice}
<p>{_esc(item["overview"])}</p>"""
    return _page(f'Putar {item["title"]} · Torra', body,
                 script=_PLAYER_JS)


_SETTINGS_JS = """
(function () {
  function post(url, body, method) {
    return fetch(url, {method: method || "POST",
      headers: {"Content-Type": "application/json"},
      body: body ? JSON.stringify(body) : undefined})
      .then(function (r) { return r.json().then(function (d) {
        if (!r.ok) throw new Error(d.error || r.status); return d; }); });
  }
  var msg = document.getElementById("settings-msg");
  function show(t) { if (msg) msg.textContent = t; }
  var form = document.getElementById("addon-form");
  if (form) form.addEventListener("submit", function (e) {
    e.preventDefault();
    var url = document.getElementById("addon-url").value.trim();
    post("/api/addons", {url: url}).then(function () {
      location.reload();
    }).catch(function (err) { show("Gagal: " + err.message); });
  });
  document.querySelectorAll("[data-remove-addon]").forEach(function (b) {
    b.addEventListener("click", function () {
      post("/api/addons/" + encodeURIComponent(b.dataset.removeAddon),
           null, "DELETE").then(function () { location.reload(); })
        .catch(function (err) { show("Gagal: " + err.message); });
    });
  });
  var sform = document.getElementById("settings-form");
  if (sform) sform.addEventListener("submit", function (e) {
    e.preventDefault();
    post("/api/settings", {
      subtitle_langs: document.getElementById("subtitle-langs").value
        .split(",").map(function (x) { return x.trim(); })
        .filter(Boolean),
      buffer_seconds: parseInt(
        document.getElementById("buffer-seconds").value, 10),
      hwdec: document.getElementById("hwdec").checked,
      player: document.getElementById("player-mode").value,
      tmdb_api_key: document.getElementById("tmdb-api-key").value.trim()
    }, "PUT").then(function () { show("Pengaturan tersimpan."); })
      .catch(function (err) { show("Gagal: " + err.message); });
  });
})();
""".strip()


def _settings_page(app: Any) -> bytes:
    settings = app.settings()
    langs = ", ".join(settings.get("subtitle_langs") or [])
    addon_rows = "".join(
        f'<li>{_esc(a.get("name") or a.get("id"))} '
        f'<span class="meta">{_esc(a.get("version") or "")} · '
        f'{_esc(a.get("url") or a.get("manifest_url") or "")}</span> '
        f'<button type="button" data-remove-addon="{_esc(a.get("id"))}">'
        f'Hapus</button></li>'
        for a in app.addons()) or '<li class="empty">Belum ada addon.</li>'
    body = f"""
<h1>Pengaturan</h1>
<p class="notice" id="settings-msg" role="status"></p>
<h2>Addon</h2>
<ul>{addon_rows}</ul>
<form id="addon-form">
<input id="addon-url" type="url" required
 placeholder="https://addon.example/manifest.json"
 aria-label="URL manifest addon" style="min-width:320px">
<button type="submit">Pasang Addon</button>
</form>
<h2>Katalog TMDB (opsional)</h2>
<p class="meta">Isi API key TMDB milikmu (gratis dari
themoviedb.org) untuk katalog poster/rating/sinopsis dari TMDB.
Kosongkan untuk memakai katalog bawaan tanpa key. Pencarian
sumber torrent selalu memakai IMDb ID filmnya.</p>
<p><label>TMDB API key
<input id="tmdb-api-key" type="password" autocomplete="off"
 value="{_esc(settings.get("tmdb_api_key", ""))}"
 placeholder="kosong = katalog bawaan"></label></p>
<h2>Pemutaran</h2>
<form id="settings-form">
<p><label>Bahasa subtitle (pisah koma)
<input id="subtitle-langs" value="{_esc(langs)}"></label></p>
<p><label>Buffer (detik)
<input id="buffer-seconds" type="number" min="10" max="300"
 value="{_esc(settings.get("buffer_seconds", 60))}"></label></p>
<p><label>Player
<select id="player-mode">
<option value="embedded"{" selected" if settings.get("player", "embedded") != "mpv" else ""}>Tertanam di Torra (default)</option>
<option value="mpv"{" selected" if settings.get("player") == "mpv" else ""}>mpv eksternal</option>
</select></label></p>
<p><label><input id="hwdec" type="checkbox"
 {"checked" if settings.get("hwdec", True) else ""}>
 Dekode hardware</label></p>
<button type="submit">Simpan</button>
</form>"""
    return _page("Pengaturan · Torra", body, script=_SETTINGS_JS)


def _error_page(status: int, message: str) -> bytes:
    body = (f'<h1>{status}</h1><p>{_esc(message)}</p>'
            f'<p><a class="button" href="/">Kembali ke Katalog</a></p>')
    return _page(f"{status} · Torra", body, script="")


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

def make_handler(catalog: Any = None, stream_resolver: Any = None,
                 app: Any = None, state: Any = None,
                 playback_fn: Any = None,
                 addon_client_factory: Any = None):
    """Build a request-handler class bound to a catalog + resolver.

    Phase 2: ``app`` (a torrent_player.api.TorraApp) enables the
    write API; without it one is built around ``state`` (TorraState,
    in-memory by default), so library/progress/settings/addons/auth
    endpoints always exist.
    """
    adapter = _CatalogAdapter(catalog)
    if app is None:
        from .api import TorraApp
        app = TorraApp(catalog, adapter, state=state,
                       playback_fn=playback_fn,
                       addon_client_factory=addon_client_factory)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "TorraUI/0.1"
        # Small page/API replies must not wait on Nagle + delayed
        # ACK (notably slow on Windows loopback).
        disable_nagle_algorithm = True

        def log_message(self, *args):  # keep stdout clean
            pass

        def do_GET(self):
            self._dispatch(head_only=False)

        def do_HEAD(self):
            self._dispatch(head_only=True)

        def do_POST(self):
            self._dispatch_write()

        do_PUT = do_DELETE = do_PATCH = do_POST

        # -- plumbing ------------------------------------------------
        def _send(self, status: int, body: bytes, content_type: str,
                  head_only: bool = False,
                  extra: dict[str, str] | None = None) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'self'; img-src 'self' data: http: "
                    "https:; media-src 'self' http: https: blob:; "
                    "style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; "
                    "base-uri 'none'; form-action 'self'")
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                if not head_only and body:
                    self.wfile.write(body)
            except ConnectionError:
                pass  # browser navigated away (incl. WinError 10053)

        def _send_html(self, status: int, body: bytes,
                       head_only: bool) -> None:
            self._send(status, body, "text/html; charset=utf-8",
                       head_only)

        def _send_json(self, status: int, payload: Any,
                       head_only: bool) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8",
                       head_only)

        def _method_not_allowed(self) -> None:
            body = json.dumps(
                {"error": "method not allowed"}).encode("utf-8")
            self._send(405, body, "application/json; charset=utf-8",
                       extra={"Allow": "GET, HEAD"})

        def _not_found(self, path: str, head_only: bool) -> None:
            if path.startswith("/api/"):
                self._send_json(404, {"error": "not found"}, head_only)
            else:
                self._send_html(
                    404, _error_page(404, "Halaman tidak ditemukan."),
                    head_only)

        # -- write API (phase 2) --------------------------------------
        def _token(self) -> str | None:
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip() or None
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == "torra_session" and value:
                    return unquote(value)
            return None

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            if length > 1_000_000:
                raise ValueError("body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                raise ValueError("JSON object body required")
            return data

        def _dispatch_write(self) -> None:
            from .api import ApiError
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            method = self.command
            try:
                body = self._read_json() if method in (
                    "POST", "PUT", "PATCH") else {}
                # Auth endpoints are open; everything else needs a
                # session only once an account exists.
                if not path.startswith("/api/auth/"):
                    app.require_auth(self._token())
                status, payload, extra = self._write_route(
                    method, path, query, body)
                body_bytes = json.dumps(
                    payload, ensure_ascii=False).encode("utf-8")
                self._send(status, body_bytes,
                           "application/json; charset=utf-8",
                           extra=extra)
            except ApiError as exc:
                self._send_json(exc.status, {"error": str(exc)}, False)
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)}, False)
            except Exception:
                self._send_json(500, {"error": "internal error"}, False)

        def _write_route(self, method, path, query, body):
            from .api import ApiError
            q = lambda name: (query.get(name) or [None])[0]
            if path == "/api/library" and method == "POST":
                return 201, app.add_library(body), None
            if path.startswith("/api/library/") and method == "DELETE":
                item_id = unquote(path[len("/api/library/"):])
                if not app.remove_library(item_id, type=q("type")):
                    raise ApiError(404, "library entry not found")
                return 200, {"removed": item_id}, None
            if path == "/api/progress" and method == "POST":
                return 200, app.set_progress(body), None
            if path.startswith("/api/progress/") and method == "DELETE":
                item_id = unquote(path[len("/api/progress/"):])
                if not app.remove_progress(item_id, type=q("type")):
                    raise ApiError(404, "progress entry not found")
                return 200, {"removed": item_id}, None
            if path == "/api/settings" and method in (
                    "POST", "PUT", "PATCH"):
                return 200, {"settings": app.update_settings(body)}, None
            if path == "/api/addons" and method == "POST":
                return 201, {"addon": app.install_addon(body)}, None
            if path.startswith("/api/addons/") and method == "DELETE":
                addon_id = unquote(path[len("/api/addons/"):])
                if not app.remove_addon(addon_id):
                    raise ApiError(404, "addon not found")
                return 200, {"removed": addon_id}, None
            if path == "/api/auth/register" and method == "POST":
                return 201, {"user": app.register(body)}, None
            if path == "/api/auth/login" and method == "POST":
                token = app.login(body)
                cookie = (f"torra_session={quote(token, safe='')}; "
                          "Path=/; HttpOnly; SameSite=Lax")
                return 200, {"token": token}, {"Set-Cookie": cookie}
            if path == "/api/auth/logout" and method == "POST":
                app.logout(self._token())
                return 200, {"ok": True}, {
                    "Set-Cookie": "torra_session=; Path=/; Max-Age=0"}
            if path == "/api/play" and method == "POST":
                return 200, app.play(body), None
            if path == "/api/play/stop" and method == "POST":
                return 200, {"stopped": app.stop_playback()}, None
            if path == "/api/sync" and method == "POST":
                return 200, {"bundle": app.import_bundle(body)}, None
            raise ApiError(404, "not found")

        # -- routing -------------------------------------------------
        def _dispatch(self, head_only: bool) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if len(path) > 1 and path.endswith("/"):
                path = path.rstrip("/")
            query = parse_qs(parsed.query)
            try:
                self._route(path, query, head_only)
            except Exception:  # catalog/resolver failure: no leak
                if path.startswith("/api/"):
                    self._send_json(500, {"error": "internal error"},
                                    head_only)
                else:
                    self._send_html(
                        500, _error_page(
                            500, "Terjadi kesalahan di server lokal."),
                        head_only)

        def _route(self, path: str, query: dict[str, list[str]],
                   head_only: bool) -> None:
            if path in ("/", "/index.html", "/search"):
                q = (query.get("q") or query.get("search") or [""])[0]
                self._send_html(200, _home_page(adapter, q.strip()),
                                head_only)
            elif path == "/library":
                self._send_html(200, _list_page(
                    "Library", adapter.library(),
                    "Library masih kosong."), head_only)
            elif path == "/continue":
                self._send_html(200, _list_page(
                    "Lanjut Menonton", adapter.continue_watching(),
                    "Belum ada tontonan yang belum selesai."),
                    head_only)
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon", head_only)
            elif path == "/api/catalog":
                items = adapter.catalog()
                self._send_json(200, {"items": items,
                                      "count": len(items)}, head_only)
            elif path == "/api/search":
                q = (query.get("q") or query.get("search") or [""])[0]
                items = adapter.search(q.strip())
                self._send_json(200, {"query": q.strip(),
                                      "items": items,
                                      "count": len(items)}, head_only)
            elif path == "/api/library":
                items = app.library_items()
                self._send_json(200, {"items": items,
                                      "count": len(items)}, head_only)
            elif path == "/api/continue":
                items = app.continue_items()
                self._send_json(200, {"items": items,
                                      "count": len(items)}, head_only)
            elif path == "/api/settings":
                self._send_json(200, {"settings": app.settings()},
                                head_only)
            elif path == "/api/addons":
                addons = app.addons()
                self._send_json(200, {"addons": addons,
                                      "count": len(addons)}, head_only)
            elif path == "/api/auth/me":
                self._send_json(200, {"user": app.me(self._token())},
                                head_only)
            elif path == "/api/sync":
                self._send_json(200, {"bundle": app.export_bundle()},
                                head_only)
            elif path.startswith("/api/subtitles/"):
                rest = path[len("/api/subtitles/"):]
                type_, _, item_id = rest.partition("/")
                subs = app.subtitles(unquote(type_), unquote(item_id))
                self._send_json(200, {"subtitles": subs,
                                      "count": len(subs)}, head_only)
            elif path == "/settings":
                self._send_html(200, _settings_page(app), head_only)
            elif path.startswith("/api/streams/"):
                rest = path[len("/api/streams/"):]
                type_, _, item_id = rest.partition("/")
                result = app.streams(unquote(type_), unquote(item_id))
                self._send_json(200, {**result,
                                      "count": len(result["streams"])},
                                head_only)
            elif path.startswith("/api/item/"):
                type_ = (query.get("type") or [None])[0]
                item = adapter.get(unquote(path[len("/api/item/"):]),
                                   type_)
                if item is None:
                    self._not_found(path, head_only)
                else:
                    self._send_json(200, {"item": item}, head_only)
            elif path.startswith("/item/"):
                type_ = (query.get("type") or [None])[0]
                video_id = (query.get("video") or [None])[0]
                item = adapter.get(unquote(path[len("/item/"):]), type_)
                if item is None:
                    self._not_found(path, head_only)
                else:
                    kind = type_ or item.get("type") or "movie"
                    if item.get("videos") and not video_id:
                        streams, errors = [], []
                    else:
                        # Stream addons match on IMDb ID, not title:
                        # episode id already embeds it; for a movie
                        # use the meta's imdb_id when present.
                        stream_id = video_id or item.get("imdb_id") \
                            or item["id"]
                        result = app.streams(kind, stream_id)
                        streams = result["streams"]
                        errors = result["errors"]
                    self._send_html(200, _detail_page(
                        item, streams, errors, video_id), head_only)
            elif path.startswith("/watch/"):
                item = adapter.get(unquote(path[len("/watch/"):]))
                if item is None:
                    self._not_found(path, head_only)
                else:
                    stream_url = _resolve_stream(stream_resolver, item)
                    self._send_html(
                        200, _player_page(item, stream_url), head_only)
            else:
                self._not_found(path, head_only)

    return Handler


class WebUIServer:
    """Serves the Torra web UI on 127.0.0.1 (ephemeral port default).

    ``catalog``: catalog object / list of items / callable; defaults
    to :class:`SampleCatalog`. Stream source, in priority order:
    ``stream_resolver`` (callable, mapping, URL template, or bridge),
    ``range_bridge`` (object with ``url``), ``stream_url`` (string,
    ``{id}`` substituted).
    """

    def __init__(self, catalog: Any = None,
                 stream_resolver: Any = None, *,
                 range_bridge: Any = None,
                 stream_url: str | None = None,
                 state: Any = None, app: Any = None,
                 playback_fn: Any = None,
                 addon_client_factory: Any = None,
                 host: str = "127.0.0.1", port: int = 0):
        resolver = stream_resolver
        if resolver is None:
            resolver = range_bridge
        if resolver is None:
            resolver = stream_url
        self.host = host
        self.app = app
        self._server = ThreadingHTTPServer(
            (host, port), make_handler(
                catalog, resolver, app=app, state=state,
                playback_fn=playback_fn,
                addon_client_factory=addon_client_factory))
        self._server.daemon_threads = True
        self._thread: threading.Thread | None = None
        self._serving = False
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        port = self._server.server_address[1]
        return f"http://{host}:{port}/"

    def start(self) -> str:
        """Start in a background thread; returns the base URL.

        Idempotent while running. A stopped server cannot restart
        (its socket is closed), so that raises instead of hanging.
        """
        with self._lock:
            if self._stopped:
                raise RuntimeError("WebUIServer already stopped")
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
                        "WebUIServer thread did not stop within 5s")
            self._stopped = True

    def serve_forever(self) -> None:
        with self._lock:
            if self._stopped:
                raise RuntimeError("WebUIServer already stopped")
            if self._thread is not None or self._serving:
                raise RuntimeError("WebUIServer already serving")
            self._serving = True
        try:
            self._server.serve_forever(poll_interval=0.05)
        finally:
            self._serving = False
            self._stopped = True
            self._server.server_close()

    def __enter__(self) -> "WebUIServer":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="torra-webui",
        description="Torra desktop web UI (addon catalog).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--state", default="~/.torra/state.json")
    args = parser.parse_args(argv)

    from pathlib import Path

    from .addon_catalog import AddonCatalog, seed_default_addons
    from .state import TorraState
    state_path = Path(args.state).expanduser()
    state = TorraState(state_path)
    seed_default_addons(state)
    server = WebUIServer(AddonCatalog(state, storage_path=state_path),
                         state=state, host=args.host, port=args.port)
    print(f"Torra UI: {server.url} (Ctrl+C untuk berhenti)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
