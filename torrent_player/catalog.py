"""Catalog layer: browse/search, library, and continue watching.

This module is deliberately dependency-free and UI-free. Content comes
from *addon sources* behind a tiny interface (see :class:`CatalogSource`),
so a real addon-style addon client, a local fake, or an in-memory list
are interchangeable. User state (library + continue watching) persists to
one local JSON file, written atomically (temp file in the same directory,
fsync, ``os.replace``) so a crash mid-write never corrupts the old state.

Item model is consistent everywhere — sources may hand back
:class:`CatalogItem` objects or plain dicts (addon-style meta dicts are
understood: ``releaseInfo`` for year, singular ``genre``, ``title`` for
name); everything leaving this module is a ``CatalogItem`` with
``id, type, name, poster, year, genres``.

Typical use::

    service = CatalogService(sources=[my_addon], storage_path="~/.torra/state.json")
    movies = service.browse(type="movie", genre="Drama")
    hits = service.search("dune", type="movie")
    service.library.add(movies[0], favorite=True)
    service.continue_watching.update(movies[0], position_seconds=754,
                                     duration_seconds=9360)
    resume_at = service.continue_watching.resume_position(movies[0])

``Library`` and ``ContinueWatching`` can also be used standalone, each
with its own path, both pointing at the same file (each preserves the
other's section), or with ``None`` for in-memory-only state. One instance
per section per process is assumed; call ``reload()`` to pick up writes
made through another instance/process.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Protocol, Union, runtime_checkable

__all__ = [
    "CatalogItem",
    "CatalogSource",
    "AddonSource",
    "InMemoryCatalogSource",
    "CatalogService",
    "CatalogStorage",
    "Library",
    "LibraryEntry",
    "ContinueWatching",
    "ContinueEntry",
    "FINISHED_THRESHOLD",
]

#: Progress strictly above this fraction counts as finished and the
#: continue-watching entry is removed (exactly 95% is kept).
FINISHED_THRESHOLD = 0.95

_STORAGE_VERSION = 1


#: Backoff between retries of a transiently locked file (see
#: :func:`_with_permission_retry`): 11 attempts over ~11.5 s.  The
#: early steps stay short so the common brief lock clears quickly;
#: the long tail covers a slow antivirus/indexer scan on Windows,
#: which can hold a just-written file well past a couple of seconds.
_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.5, 2.0, 2.5, 3.0)


def _with_permission_retry(operation):
    """Run ``operation()``, retrying transient ``PermissionError``.

    On Windows, touching a file that another handle briefly holds
    open (antivirus/indexer scan, a reader/writer that has not
    closed yet) fails with WinError 5/32 even though the same call
    succeeds a moment later; POSIX allows it unconditionally.  Only
    ``PermissionError`` is retried, and the final failure is
    re-raised unchanged -- a genuinely locked or read-only file
    still surfaces as an error, just after the retry window.
    """
    for delay in (*_RETRY_DELAYS, None):
        try:
            return operation()
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)


def _replace_with_retry(src, dst) -> None:
    """``os.replace`` with retry on a transient Windows lock."""
    _with_permission_retry(lambda: os.replace(src, dst))


def _read_text_with_retry(path: Path) -> str:
    """Read ``path`` as UTF-8, retrying a transient Windows lock.

    A directory is not a transient lock, so it fails immediately
    instead of burning the whole retry window.
    """
    if path.is_dir():
        return path.read_text(encoding="utf-8")
    return _with_permission_retry(
        lambda: path.read_text(encoding="utf-8"))


def _mkdir_with_retry(parent: Path) -> None:
    """``mkdir(parents=True, exist_ok=True)`` with lock retry.

    Another process creating the directory first (or a scanner
    briefly holding it) is success, not an error, once the
    directory is actually there.
    """
    for delay in (*_RETRY_DELAYS, None):
        try:
            parent.mkdir(parents=True, exist_ok=True)
            return
        except FileExistsError:
            if parent.is_dir():
                return
            raise
        except PermissionError:
            if parent.is_dir():
                return
            if delay is None:
                raise
            time.sleep(delay)


def _unlink_with_retry(path) -> None:
    """Remove a temp file, retrying a transient Windows lock.

    Already-gone is success; a lock that outlasts the retry window
    still raises ``PermissionError`` for the caller to handle.
    """
    try:
        _with_permission_retry(lambda: os.unlink(path))
    except FileNotFoundError:
        pass

_YEAR_RE = re.compile(r"(?:19|20)\d{2}")

ItemLike = Union["CatalogItem", Mapping]
Clock = Callable[[], float]


def _parse_year(value: object) -> Optional[int]:
    """Best-effort year: 2024, "2024", and "2024-2025" all give 2024."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1900 <= value <= 2099 else None
    if isinstance(value, str):
        match = _YEAR_RE.search(value)
        return int(match.group()) if match else None
    return None


def _normalize_genres(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raw = [g for g in re.split(r"[,/]", value)]
    elif isinstance(value, Iterable):
        raw = list(value)
    else:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for genre in raw:
        if not isinstance(genre, str):
            continue
        genre = genre.strip()
        if genre and genre.casefold() not in seen:
            seen.add(genre.casefold())
            out.append(genre)
    return tuple(out)


@dataclass(frozen=True)
class CatalogItem:
    """One catalog entry (movie, series, ...), normalized.

    ``type`` is lower-cased ("movie", "series"); ``poster`` is a URL or
    ``None``; ``year`` is an int or ``None`` when unknown; ``genres`` is
    a tuple of display names, de-duplicated case-insensitively.
    Identity is ``(type, id)`` — the same id under two types is two items.
    """

    id: str
    type: str
    name: str
    poster: Optional[str] = None
    year: Optional[int] = None
    genres: tuple[str, ...] = ()
    rating: Optional[float] = None
    overview: Optional[str] = None
    runtime: Optional[str] = None
    imdb_id: Optional[str] = None

    def __post_init__(self) -> None:
        item_id = str(self.id).strip() if self.id is not None else ""
        item_type = str(self.type).strip().lower() if self.type else ""
        name = str(self.name).strip() if self.name else ""
        if not item_id or not item_type or not name:
            raise ValueError(
                f"catalog item needs non-empty id/type/name, got "
                f"id={self.id!r} type={self.type!r} name={self.name!r}"
            )
        poster = str(self.poster).strip() if self.poster else None
        object.__setattr__(self, "id", item_id)
        object.__setattr__(self, "type", item_type)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "poster", poster or None)
        object.__setattr__(self, "year", _parse_year(self.year))
        object.__setattr__(self, "genres", _normalize_genres(self.genres))
        rating = self.rating
        if isinstance(rating, bool):
            rating = None
        elif rating is not None:
            try:
                rating = float(rating)
            except (TypeError, ValueError):
                rating = None
        object.__setattr__(self, "rating", rating)
        overview = str(self.overview).strip() if self.overview else None
        object.__setattr__(self, "overview", overview or None)
        runtime = str(self.runtime).strip() if self.runtime else None
        object.__setattr__(self, "runtime", runtime or None)
        imdb = str(self.imdb_id).strip() if self.imdb_id else None
        if imdb is None and item_id.startswith("tt"):
            imdb = item_id.split(":")[0]
        object.__setattr__(self, "imdb_id", imdb or None)

    @property
    def key(self) -> tuple[str, str]:
        return (self.type, self.id)

    @classmethod
    def from_dict(cls, data: ItemLike) -> "CatalogItem":
        """Build from a dict (ours or addon-style meta) or pass through."""
        if isinstance(data, CatalogItem):
            return data
        if not isinstance(data, Mapping):
            raise ValueError(f"catalog item must be a dict, got {type(data).__name__}")
        year = data.get("year", data.get("releaseInfo", data.get("release_info")))
        genres = data.get("genres", data.get("genre"))
        return cls(
            id=data.get("id", ""),
            type=data.get("type", ""),
            name=data.get("name", data.get("title", "")),
            poster=data.get("poster") or data.get("poster_url"),
            year=year,
            genres=genres if genres is not None else (),
            rating=data.get("rating", data.get("imdbRating",
                                                data.get("imdb_rating"))),
            overview=data.get("overview") or data.get("description"),
            runtime=data.get("runtime"),
            imdb_id=data.get("imdb_id") or data.get("imdbId"),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "name": self.name,
            "poster": self.poster,
            "year": self.year,
            "genres": list(self.genres),
            "rating": self.rating,
            "overview": self.overview,
            "runtime": self.runtime,
            "imdb_id": self.imdb_id,
        }


@runtime_checkable
class CatalogSource(Protocol):
    """Interface an addon content source implements.

    Both methods return an iterable of :class:`CatalogItem` or dicts in
    the source's preferred order (ranking is preserved). ``type``/``genre``
    are hints the source may use to narrow its query; the service filters
    again locally, so a source may ignore them and return everything.
    ``search`` is optional: without it the service falls back to a
    case-insensitive substring match over ``browse()``.
    """

    def browse(self, type: Optional[str] = None,
               genre: Optional[str] = None) -> Iterable[ItemLike]:
        ...

    def search(self, query: str,
               type: Optional[str] = None) -> Iterable[ItemLike]:
        ...


#: Alias matching the "addon source" wording of the roadmap.
AddonSource = CatalogSource


class InMemoryCatalogSource:
    """Reference/fake source over a fixed list of items.

    Useful for demos, UI development, and tests. Items are validated up
    front; search ranks prefix matches before substring matches.
    """

    def __init__(self, items: Iterable[ItemLike] = ()):
        self._items = [CatalogItem.from_dict(i) for i in items]

    def browse(self, type: Optional[str] = None,
               genre: Optional[str] = None) -> list[CatalogItem]:
        return [i for i in self._items if _matches(i, type=type, genre=genre)]

    def search(self, query: str,
               type: Optional[str] = None) -> list[CatalogItem]:
        needle = query.strip().casefold()
        if not needle:
            return []
        hits = [i for i in self._items
                if needle in i.name.casefold() and _matches(i, type=type)]
        hits.sort(key=lambda i: (not i.name.casefold().startswith(needle),
                                 i.name.casefold()))
        return hits


def _matches(item: CatalogItem, type: Optional[str] = None,
             genre: Optional[str] = None, year: Optional[int] = None) -> bool:
    if type is not None and item.type != type.strip().lower():
        return False
    if genre is not None and genre.strip().casefold() not in {
            g.casefold() for g in item.genres}:
        return False
    if year is not None and item.year != year:
        return False
    return True


def _normalize_items(raw: Iterable[ItemLike]) -> list[CatalogItem]:
    """Coerce source output to items, skipping malformed entries and
    de-duplicating by (type, id), first occurrence wins."""
    out: list[CatalogItem] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw or ():
        try:
            item = CatalogItem.from_dict(entry)
        except (ValueError, TypeError):
            continue  # one bad meta from an addon must not blank the catalog
        if item.key not in seen:
            seen.add(item.key)
            out.append(item)
    return out


def _page(items: list[CatalogItem], skip: int,
          limit: Optional[int]) -> list[CatalogItem]:
    if skip < 0:
        raise ValueError("skip must be >= 0")
    if limit is not None and limit <= 0:
        raise ValueError("limit must be > 0 or None")
    return items[skip:] if limit is None else items[skip:skip + limit]


_SORTS = {
    None: None,
    "name": lambda i: i.name.casefold(),
    "year_asc": lambda i: (i.year is None, i.year or 0, i.name.casefold()),
    "year_desc": lambda i: (i.year is None, -(i.year or 0), i.name.casefold()),
}


class CatalogService:
    """Browse/search across addon sources, plus library/continue-watching.

    ``sources`` is one source or an iterable of them; results merge in
    source order, de-duplicated by (type, id). A failing source is
    skipped (one broken addon should not blank the home screen) unless
    ``strict=True``, in which case its exception propagates.

    ``storage_path`` is where library + continue-watching state lives as
    one JSON file; ``None`` keeps that state in memory only.
    """

    def __init__(self, sources=(), storage_path=None, *, strict: bool = False,
                 clock: Clock = time.time):
        if sources is None:
            sources = ()
        elif hasattr(sources, "browse") or hasattr(sources, "search"):
            sources = (sources,)
        self._sources = list(sources)
        self._strict = strict
        storage = CatalogStorage(storage_path)
        self.library = Library(storage, clock=clock)
        self.continue_watching = ContinueWatching(storage, clock=clock)

    # -- querying -----------------------------------------------------

    def _collect(self, call) -> list[CatalogItem]:
        merged: list[CatalogItem] = []
        seen: set[tuple[str, str]] = set()
        for source in self._sources:
            try:
                raw = call(source)
            except Exception:
                if self._strict:
                    raise
                continue
            for item in _normalize_items(raw):
                if item.key not in seen:
                    seen.add(item.key)
                    merged.append(item)
        return merged

    def browse(self, type: Optional[str] = None, genre: Optional[str] = None,
               year: Optional[int] = None, *, sort: Optional[str] = None,
               skip: int = 0, limit: Optional[int] = None) -> list[CatalogItem]:
        """Catalog rows, source order unless ``sort`` is given
        ("name", "year_asc", "year_desc"). Filters are case-insensitive
        and applied locally even if the source already filtered."""
        if sort not in _SORTS:
            raise ValueError(f"unknown sort {sort!r}; use one of "
                             f"{sorted(s for s in _SORTS if s)}")
        items = self._collect(lambda s: s.browse(type=type, genre=genre))
        items = [i for i in items if _matches(i, type=type, genre=genre, year=year)]
        if _SORTS[sort] is not None:
            items.sort(key=_SORTS[sort])
        return _page(items, skip, limit)

    def search(self, query: str, type: Optional[str] = None,
               genre: Optional[str] = None, year: Optional[int] = None,
               *, skip: int = 0,
               limit: Optional[int] = None) -> list[CatalogItem]:
        """Search all sources. Blank query returns []. Source ranking is
        preserved and results are *not* re-filtered by name (an addon may
        legitimately return fuzzy matches); type/genre/year still apply.
        Sources without ``search`` fall back to substring-matching browse.
        """
        needle = (query or "").strip()
        if not needle:
            return []

        def call(source):
            search = getattr(source, "search", None)
            if callable(search):
                return search(needle, type=type)
            folded = needle.casefold()
            return [i for i in _normalize_items(source.browse(type=type))
                    if folded in i.name.casefold()]

        items = self._collect(call)
        items = [i for i in items if _matches(i, type=type, genre=genre, year=year)]
        return _page(items, skip, limit)


class CatalogStorage:
    """One JSON document holding named sections, written atomically.

    ``path=None`` means in-memory only. A missing/empty file reads as an
    empty document; a corrupt file raises ``ValueError`` and is never
    overwritten, so user state is not silently wiped. Saving re-reads the
    file first and replaces only the caller's section, preserving other
    sections (and unknown keys) written by anyone else.
    """

    def __init__(self, path=None):
        self.path: Optional[Path] = (
            Path(path).expanduser() if path is not None else None)
        self._lock = threading.RLock()
        self._doc: dict = self._read()

    def _read(self) -> dict:
        if self.path is None:
            return {}
        try:
            # No exists() pre-check: the file can vanish (or a lock
            # can clear) between the check and the read, and an
            # inaccessible file must not masquerade as an empty one.
            text = _read_text_with_retry(self.path).strip()
        except FileNotFoundError:
            return {}
        if not text:
            return {}
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"catalog storage {self.path} is corrupt JSON ({exc}); "
                f"refusing to overwrite it") from exc
        if not isinstance(doc, dict):
            raise ValueError(
                f"catalog storage {self.path} must contain a JSON object")
        return doc

    def section(self, name: str) -> list:
        with self._lock:
            value = self._doc.get(name)
            return copy.deepcopy(value) if isinstance(value, list) else []

    def save_section(self, name: str, value: list) -> None:
        with self._lock:
            doc = self._read() if self.path is not None else dict(self._doc)
            doc["version"] = _STORAGE_VERSION
            doc[name] = copy.deepcopy(value)
            if self.path is not None:
                self._write_atomic(doc)
            self._doc = doc

    def reload(self) -> None:
        with self._lock:
            self._doc = self._read()

    def _write_atomic(self, doc: dict) -> None:
        assert self.path is not None
        parent = self.path.parent
        _mkdir_with_retry(parent)
        fd, tmp_name = _with_permission_retry(lambda: tempfile.mkstemp(
            dir=str(parent), prefix=self.path.name + ".", suffix=".tmp"))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            _replace_with_retry(tmp_name, self.path)
        except BaseException:
            try:
                _unlink_with_retry(tmp_name)
            except OSError:
                # The temp file got its full retry window; do not
                # mask the original write failure with a cleanup
                # failure (a leftover .tmp is the lesser evil).
                pass
            raise
        if os.name == "nt":
            return  # no directory fsync on Windows
        try:  # make the rename itself durable where the FS supports it
            dir_fd = os.open(str(parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def _as_storage(storage_or_path) -> CatalogStorage:
    if isinstance(storage_or_path, CatalogStorage):
        return storage_or_path
    return CatalogStorage(storage_or_path)


def _lookup_key(item_or_id, type: Optional[str]) -> Optional[tuple]:
    """Resolve an item/dict/id reference to a key, or an id-only marker.

    Returns ``(type, id)`` when the type is known, ``(None, id)`` for a
    bare id without type (matches any type), or ``None`` if unusable.
    """
    if isinstance(item_or_id, (CatalogItem, Mapping)):
        try:
            return CatalogItem.from_dict(item_or_id).key
        except ValueError:
            return None
    if item_or_id is None:
        return None
    item_id = str(item_or_id).strip()
    if not item_id:
        return None
    return (type.strip().lower(), item_id) if type else (None, item_id)


def _key_matches(key: tuple, entry_key: tuple[str, str]) -> bool:
    return key[1] == entry_key[1] and (key[0] is None or key[0] == entry_key[0])


@dataclass(frozen=True)
class LibraryEntry:
    item: CatalogItem
    watchlist: bool = True
    favorite: bool = False
    added_at: float = 0.0

    def to_dict(self) -> dict:
        return {"item": self.item.to_dict(), "watchlist": self.watchlist,
                "favorite": self.favorite, "added_at": self.added_at}


class Library:
    """Watchlist + favorites, persisted as one section of the JSON file.

    An item carries two independent flags; an entry exists while at
    least one flag is set. Re-adding an item merges flags and refreshes
    its metadata without resetting ``added_at``. Listings are newest
    first. Lookups accept a ``CatalogItem``, a dict, or a bare id
    (optionally with ``type=`` to disambiguate).
    """

    _SECTION = "library"

    def __init__(self, storage_or_path=None, *, clock: Clock = time.time):
        self._storage = _as_storage(storage_or_path)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], LibraryEntry] = {}
        self._load()

    # -- persistence --------------------------------------------------

    def _load(self) -> None:
        entries: dict[tuple[str, str], LibraryEntry] = {}
        for raw in self._storage.section(self._SECTION):
            try:
                entry = LibraryEntry(
                    item=CatalogItem.from_dict(raw["item"]),
                    watchlist=bool(raw.get("watchlist", True)),
                    favorite=bool(raw.get("favorite", False)),
                    added_at=float(raw.get("added_at", 0.0)),
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue  # skip a malformed entry, keep the rest
            if entry.watchlist or entry.favorite:
                entries[entry.item.key] = entry
        self._entries = entries

    def _save(self) -> None:
        ordered = sorted(self._entries.values(), key=lambda e: e.added_at)
        self._storage.save_section(
            self._SECTION, [e.to_dict() for e in ordered])

    def reload(self) -> None:
        with self._lock:
            self._storage.reload()
            self._load()

    # -- mutation -----------------------------------------------------

    def add(self, item: ItemLike, *, watchlist: bool = True,
            favorite: bool = False) -> LibraryEntry:
        """Add (or merge flags into) an item. At least one flag must be set."""
        if not watchlist and not favorite:
            raise ValueError("add() needs watchlist and/or favorite set")
        catalog_item = CatalogItem.from_dict(item)
        with self._lock:
            existing = self._entries.get(catalog_item.key)
            entry = LibraryEntry(
                item=catalog_item,
                watchlist=watchlist or (existing.watchlist if existing else False),
                favorite=favorite or (existing.favorite if existing else False),
                added_at=existing.added_at if existing else self._clock(),
            )
            self._entries[catalog_item.key] = entry
            self._save()
            return entry

    def _set_flag(self, item: ItemLike, flag: str, value: bool) -> bool:
        """Set one flag, creating the entry if needed. Returns the flag.
        Clearing the last remaining flag removes the entry entirely."""
        catalog_item = CatalogItem.from_dict(item)
        with self._lock:
            existing = self._entries.get(catalog_item.key)
            flags = {"watchlist": existing.watchlist if existing else False,
                     "favorite": existing.favorite if existing else False}
            flags[flag] = value
            if not any(flags.values()):
                self._entries.pop(catalog_item.key, None)
            else:
                self._entries[catalog_item.key] = LibraryEntry(
                    item=catalog_item,
                    added_at=existing.added_at if existing else self._clock(),
                    **flags)
            self._save()
            return value

    def set_watchlist(self, item: ItemLike, value: bool = True) -> bool:
        return self._set_flag(item, "watchlist", bool(value))

    def set_favorite(self, item: ItemLike, value: bool = True) -> bool:
        return self._set_flag(item, "favorite", bool(value))

    def toggle_watchlist(self, item: ItemLike) -> bool:
        return self.set_watchlist(item, not self.in_watchlist(item))

    def toggle_favorite(self, item: ItemLike) -> bool:
        return self.set_favorite(item, not self.is_favorite(item))

    def remove(self, item_or_id, type: Optional[str] = None) -> bool:
        """Remove an entry entirely; True if one was present."""
        key = _lookup_key(item_or_id, type)
        if key is None:
            return False
        with self._lock:
            doomed = [k for k in self._entries if _key_matches(key, k)]
            for k in doomed:
                del self._entries[k]
            if doomed:
                self._save()
            return bool(doomed)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._save()

    # -- queries ------------------------------------------------------

    def get(self, item_or_id, type: Optional[str] = None) -> Optional[LibraryEntry]:
        key = _lookup_key(item_or_id, type)
        if key is None:
            return None
        with self._lock:
            for entry_key, entry in self._entries.items():
                if _key_matches(key, entry_key):
                    return entry
        return None

    def __contains__(self, item_or_id) -> bool:
        return self.get(item_or_id) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def in_watchlist(self, item_or_id, type: Optional[str] = None) -> bool:
        entry = self.get(item_or_id, type)
        return bool(entry and entry.watchlist)

    def is_favorite(self, item_or_id, type: Optional[str] = None) -> bool:
        entry = self.get(item_or_id, type)
        return bool(entry and entry.favorite)

    def entries(self, *, watchlist: Optional[bool] = None,
                favorite: Optional[bool] = None,
                type: Optional[str] = None) -> list[LibraryEntry]:
        """Entries newest first, optionally filtered by flag/type."""
        with self._lock:
            # Index tie-break: with equal timestamps the later-added
            # entry still lists first.
            ordered = [e for _, e in sorted(
                enumerate(self._entries.values()),
                key=lambda p: (p[1].added_at, p[0]), reverse=True)]
        return [e for e in ordered
                if (watchlist is None or e.watchlist == watchlist)
                and (favorite is None or e.favorite == favorite)
                and _matches(e.item, type=type)]

    def items(self, **filters) -> list[CatalogItem]:
        return [e.item for e in self.entries(**filters)]

    def watchlist(self, type: Optional[str] = None) -> list[CatalogItem]:
        return self.items(watchlist=True, type=type)

    def favorites(self, type: Optional[str] = None) -> list[CatalogItem]:
        return self.items(favorite=True, type=type)


@dataclass(frozen=True)
class ContinueEntry:
    item: CatalogItem
    position_seconds: float
    duration_seconds: Optional[float] = None
    video_id: Optional[str] = None  # episode id for series, else None
    updated_at: float = 0.0

    @property
    def progress(self) -> Optional[float]:
        """Watched fraction 0..1, or None when duration is unknown."""
        if not self.duration_seconds:
            return None
        return min(max(self.position_seconds / self.duration_seconds, 0.0), 1.0)

    @property
    def remaining_seconds(self) -> Optional[float]:
        if not self.duration_seconds:
            return None
        return max(self.duration_seconds - self.position_seconds, 0.0)

    def to_dict(self) -> dict:
        return {"item": self.item.to_dict(),
                "position_seconds": self.position_seconds,
                "duration_seconds": self.duration_seconds,
                "video_id": self.video_id,
                "updated_at": self.updated_at}


class ContinueWatching:
    """Resume positions, newest first, persisted as one JSON section.

    ``update()`` records progress; progress strictly above
    :data:`FINISHED_THRESHOLD` (95%) — or a position of 0 — removes the
    entry instead of storing it, so finished titles leave the row.
    Unknown duration is allowed: the position is kept, ``progress`` is
    ``None``, and nothing auto-finishes. For series pass ``video_id``
    (episode id); the latest episode replaces the previous entry.
    """

    _SECTION = "continue_watching"

    def __init__(self, storage_or_path=None, *, clock: Clock = time.time):
        self._storage = _as_storage(storage_or_path)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[tuple[str, str], ContinueEntry] = {}
        self._load()

    # -- persistence --------------------------------------------------

    def _load(self) -> None:
        entries: dict[tuple[str, str], ContinueEntry] = {}
        for raw in self._storage.section(self._SECTION):
            try:
                duration = raw.get("duration_seconds")
                entry = ContinueEntry(
                    item=CatalogItem.from_dict(raw["item"]),
                    position_seconds=float(raw["position_seconds"]),
                    duration_seconds=float(duration) if duration else None,
                    video_id=raw.get("video_id") or None,
                    updated_at=float(raw.get("updated_at", 0.0)),
                )
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if entry.position_seconds > 0:
                entries[entry.item.key] = entry
        self._entries = entries

    def _save(self) -> None:
        ordered = sorted(self._entries.values(), key=lambda e: e.updated_at)
        self._storage.save_section(
            self._SECTION, [e.to_dict() for e in ordered])

    def reload(self) -> None:
        with self._lock:
            self._storage.reload()
            self._load()

    # -- mutation -----------------------------------------------------

    def update(self, item: ItemLike, position_seconds: float,
               duration_seconds: Optional[float] = None, *,
               video_id: Optional[str] = None) -> Optional[ContinueEntry]:
        """Record progress. Returns the stored entry, or ``None`` when the
        title counts as finished (>95%) or not started (position 0) and
        any existing entry was removed."""
        position = float(position_seconds)
        if position < 0:
            raise ValueError("position_seconds must be >= 0")
        duration = float(duration_seconds) if duration_seconds else None
        if duration is not None and duration <= 0:
            duration = None
        catalog_item = CatalogItem.from_dict(item)
        with self._lock:
            finished = duration is not None and \
                position / duration > FINISHED_THRESHOLD
            if position == 0 or finished:
                if self._entries.pop(catalog_item.key, None) is not None:
                    self._save()
                return None
            entry = ContinueEntry(
                item=catalog_item,
                position_seconds=position,
                duration_seconds=duration,
                video_id=str(video_id) if video_id else None,
                updated_at=self._clock(),
            )
            # Re-insert so equal timestamps still order by recency.
            self._entries.pop(catalog_item.key, None)
            self._entries[catalog_item.key] = entry
            self._save()
            return entry

    def remove(self, item_or_id, type: Optional[str] = None) -> bool:
        key = _lookup_key(item_or_id, type)
        if key is None:
            return False
        with self._lock:
            doomed = [k for k in self._entries if _key_matches(key, k)]
            for k in doomed:
                del self._entries[k]
            if doomed:
                self._save()
            return bool(doomed)

    def mark_finished(self, item_or_id, type: Optional[str] = None) -> bool:
        """Explicitly finish a title (same as removing its entry)."""
        return self.remove(item_or_id, type)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._save()

    # -- queries ------------------------------------------------------

    def get(self, item_or_id, type: Optional[str] = None) -> Optional[ContinueEntry]:
        key = _lookup_key(item_or_id, type)
        if key is None:
            return None
        with self._lock:
            for entry_key, entry in self._entries.items():
                if _key_matches(key, entry_key):
                    return entry
        return None

    def resume_position(self, item_or_id,
                        type: Optional[str] = None) -> Optional[float]:
        entry = self.get(item_or_id, type)
        return entry.position_seconds if entry else None

    def __contains__(self, item_or_id) -> bool:
        return self.get(item_or_id) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def entries(self, type: Optional[str] = None) -> list[ContinueEntry]:
        """Entries most recently watched first."""
        with self._lock:
            # Dict order is update order (update re-inserts); the index
            # tie-break keeps most-recent-first for equal timestamps.
            ordered = [e for _, e in sorted(
                enumerate(self._entries.values()),
                key=lambda p: (p[1].updated_at, p[0]), reverse=True)]
        return [e for e in ordered if _matches(e.item, type=type)]

    def items(self, type: Optional[str] = None) -> list[CatalogItem]:
        return [e.item for e in self.entries(type=type)]
