"""Torra application service behind the web UI write API (phase 2).

One object owns every mutation the UI can make, so the HTTP layer
stays a thin translator:

* library add/remove and progress / continue-watching, server-side.
  When the injected catalog is a ``CatalogService`` its persisted
  ``Library``/``ContinueWatching`` stores are written directly;
  otherwise an in-memory overlay is merged over the read catalog
  (sample data, fakes) so writes are still visible immediately.
* settings + addon management + optional local accounts, delegated
  to :class:`torrent_player.state.TorraState` (persisted JSON).
* subtitle aggregation across installed addons.
* playback start (magnet / addon stream) via
  :mod:`torrent_player.playback`, with dependency failures surfaced
  as a typed error the HTTP layer maps to 503.

Auth model (local, optional): while no account exists the local UI
is open, as before. Once an account is registered, write endpoints
require a session token (``Authorization: Bearer`` or the
``torra_session`` cookie); reads stay open on localhost.
"""
from __future__ import annotations

import re
import threading
from typing import Any, Callable, Mapping

__all__ = ["TorraApp", "ApiError", "AuthRequired"]


class ApiError(Exception):
    """Client-visible API failure with an HTTP status."""

    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


class AuthRequired(ApiError):
    def __init__(self, message: str = "login required"):
        super().__init__(401, message)


def _item_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """CatalogItem-shaped dict from a UI item / request body."""
    return {
        "id": str(raw.get("id") or raw.get("item_id") or "").strip(),
        "type": str(raw.get("type") or "movie").strip().lower(),
        "name": str(raw.get("name") or raw.get("title") or "").strip(),
        "poster": raw.get("poster"),
        "year": raw.get("year"),
        "genres": raw.get("genres") or [],
    }



_URL_RE = re.compile(r"(?:https?://|magnet:\?)\S+")


def _human_error(message: str) -> str:
    """Error text safe to show in the UI: no raw URLs / magnets."""
    text = _URL_RE.sub("", str(message))
    text = re.sub(r"\s{2,}", " ", text).strip(" -:;,")
    return text or "pemutaran gagal dimulai"


class TorraApp:
    """Write-side service; see module docstring.

    ``catalog`` is the raw injected catalog (for store detection),
    ``adapter`` the web UI's normalized read adapter, ``state`` a
    TorraState (in-memory default), ``playback_fn`` an injectable
    ``(body) -> dict`` for tests, ``addon_client_factory`` an
    injectable ``url -> client`` for subtitle/addon tests.
    """

    def __init__(self, catalog: Any, adapter: Any, state: Any = None,
                 playback_fn: Callable[[dict], dict] | None = None,
                 addon_client_factory: Callable[[str], Any] | None = None):
        self._catalog = catalog
        self._adapter = adapter
        if state is None:
            from .state import TorraState
            state = TorraState()
        self.state = state
        self._playback_fn = playback_fn
        self._client_factory = addon_client_factory
        self._lock = threading.RLock()
        # Overlay used only when the catalog has no writable stores.
        self._lib_added: dict[str, dict] = {}
        self._lib_removed: set[str] = set()
        self._progress: dict[str, dict] = {}
        self._sessions: list[Any] = []  # live PlaybackSessions

    # -- store detection ----------------------------------------------
    @property
    def _library_store(self):
        store = getattr(self._catalog, "library", None)
        return store if hasattr(store, "add") and hasattr(store, "remove") \
            else None

    @property
    def _continue_store(self):
        store = getattr(self._catalog, "continue_watching", None)
        return store if hasattr(store, "update") else None

    # -- auth ----------------------------------------------------------
    def auth_required(self) -> bool:
        has = getattr(self.state, "has_users", None)
        return bool(has()) if callable(has) else False

    def require_auth(self, token: str | None) -> dict | None:
        if not self.auth_required():
            return None
        user = self.state.user_for_token(token) if token else None
        if user is None:
            raise AuthRequired()
        return user

    def register(self, body: Mapping[str, Any]) -> dict:
        return self.state.register(str(body.get("username") or ""),
                                   str(body.get("password") or ""))

    def login(self, body: Mapping[str, Any]) -> str:
        return self.state.login(str(body.get("username") or ""),
                                str(body.get("password") or ""))

    def logout(self, token: str | None) -> None:
        if token:
            self.state.logout(token)

    def me(self, token: str | None) -> dict | None:
        return self.state.user_for_token(token) if token else None

    # -- library -------------------------------------------------------
    def _resolve_item(self, body: Mapping[str, Any]) -> dict:
        raw = body.get("item")
        if isinstance(raw, Mapping) and raw.get("id"):
            item = _item_dict(raw)
            if item["name"]:
                return item
            found = self._adapter.get(item["id"])
            if found:
                return _item_dict(found)
            raise ApiError(400, "item.name is required for unknown items")
        item_id = str(body.get("item_id") or body.get("id") or "").strip()
        if not item_id:
            raise ApiError(400, "item_id or item is required")
        found = self._adapter.get(item_id)
        if found is None:
            raise ApiError(404, f"item not found: {item_id}")
        return _item_dict(found)

    def library_items(self) -> list[dict]:
        items = [dict(i) for i in self._adapter.library()
                 if i["id"] not in self._lib_removed]
        seen = {i["id"] for i in items}
        for item_id, item in self._lib_added.items():
            if item_id not in seen:
                items.append(dict(item))
        for item in items:
            item["in_library"] = True
        return items

    def add_library(self, body: Mapping[str, Any]) -> dict:
        item = self._resolve_item(body)
        favorite = bool(body.get("favorite"))
        with self._lock:
            self._lib_removed.discard(item["id"])
            store = self._library_store
            if store is not None:
                store.add(item, watchlist=True, favorite=favorite)
            else:
                ui_item = self._adapter.get(item["id"]) or {
                    **item, "title": item["name"], "overview": "",
                    "rating": None, "runtime": None, "stream_url": None,
                    "progress": 0.0}
                ui_item = dict(ui_item)
                ui_item["in_library"] = True
                self._lib_added[item["id"]] = ui_item
        return {"item": item, "in_library": True, "favorite": favorite}

    def remove_library(self, item_id: str,
                       type: str | None = None) -> bool:
        with self._lock:
            removed = self._lib_added.pop(item_id, None) is not None
            store = self._library_store
            if store is not None:
                removed = store.remove(item_id, type=type) or removed
            else:
                # Hide a catalog-flagged entry too.
                if any(i["id"] == item_id
                       for i in self._adapter.library()):
                    self._lib_removed.add(item_id)
                    removed = True
            return removed

    # -- progress / continue watching ---------------------------------
    def continue_items(self) -> list[dict]:
        items = [dict(i) for i in self._adapter.continue_watching()
                 if i["id"] not in self._progress]
        items.extend(dict(i) for i in self._progress.values()
                     if i.get("progress"))
        return items

    def set_progress(self, body: Mapping[str, Any]) -> dict:
        item = self._resolve_item(body)
        try:
            position = float(body.get("position_seconds"))
        except (TypeError, ValueError):
            raise ApiError(400, "position_seconds is required")
        duration = body.get("duration_seconds")
        duration = float(duration) if duration else None
        video_id = body.get("video_id") or None
        with self._lock:
            store = self._continue_store
            if store is not None:
                entry = store.update(item, position, duration,
                                     video_id=video_id)
                finished = entry is None
            else:
                finished = position == 0 or (
                    duration and position / duration > 0.95)
                if finished:
                    self._progress.pop(item["id"], None)
                else:
                    ui_item = dict(self._adapter.get(item["id"]) or {
                        **item, "title": item["name"], "overview": "",
                        "rating": None, "runtime": None,
                        "stream_url": None, "in_library": False})
                    ui_item["progress"] = (
                        min(1.0, position / duration) if duration else 0.0)
                    ui_item["position_seconds"] = position
                    ui_item["duration_seconds"] = duration
                    ui_item["video_id"] = video_id
                    self._progress[item["id"]] = ui_item
        return {"item": item, "position_seconds": position,
                "duration_seconds": duration, "finished": bool(finished)}

    def remove_progress(self, item_id: str,
                        type: str | None = None) -> bool:
        with self._lock:
            removed = self._progress.pop(item_id, None) is not None
            store = self._continue_store
            if store is not None:
                removed = store.remove(item_id, type=type) or removed
            return removed

    # -- settings / addons / sync --------------------------------------
    def settings(self) -> dict:
        return self.state.settings

    def update_settings(self, body: Mapping[str, Any]) -> dict:
        return self.state.update_settings(dict(body))

    def addons(self) -> list[dict]:
        return self.state.addons()

    def install_addon(self, body: Mapping[str, Any]) -> dict:
        url = str(body.get("url") or "").strip()
        if not url:
            raise ApiError(400, "url is required")
        return self.state.install_addon(
            url, client_factory=self._client_factory)

    def remove_addon(self, id_or_url: str) -> bool:
        return self.state.remove_addon(id_or_url)

    def export_bundle(self) -> dict:
        return self.state.export_bundle()

    def import_bundle(self, body: Mapping[str, Any]) -> dict:
        self.state.import_bundle(dict(body))
        return self.state.export_bundle()

    # -- subtitles ------------------------------------------------------
    def _addon_clients(self) -> list[Any]:
        clients = []
        for addon in self.state.addons():
            url = addon.get("url") or addon.get("manifest_url")
            if not url:
                continue
            if self._client_factory is not None:
                clients.append(self._client_factory(url))
            else:
                from .addons import AddonClient
                clients.append(AddonClient(url))
        return clients

    def subtitles(self, type: str, item_id: str) -> list[dict]:
        from .subtitles import aggregate_subtitles
        langs = self.state.settings.get("subtitle_langs") or None
        return aggregate_subtitles(self._addon_clients(), type, item_id,
                                   langs=langs)

    # -- streams ---------------------------------------------------------
    def streams(self, type: str, item_id: str) -> dict:
        """Sources for a title/episode from the catalog's stream
        addons, seeders-sorted; honest errors when an addon is down."""
        fn = getattr(self._catalog, "streams", None)
        if not callable(fn):
            return {"streams": [], "errors": []}
        streams = fn(type, item_id)
        errors = list(getattr(self._catalog, "last_errors", []) or [])
        return {"streams": streams, "errors": errors}

    # -- playback --------------------------------------------------------
    def play(self, body: Mapping[str, Any]) -> dict:
        """Start playback in the configured player.

        Default (``player: embedded``): nothing external launches;
        the response carries ``stream_url`` for the in-page HTML5
        player only.  ``player: mpv`` (a Settings opt-in) launches
        the external player and the response carries no URL at all,
        so the UI never shows the local bridge address.  Errors are
        sanitized the same way.
        """
        mode = str(self.state.settings.get("player")
                   or "embedded").lower()
        embedded = mode != "mpv"
        if self._playback_fn is not None:
            result = dict(self._playback_fn(
                {**dict(body), "player": mode, "embedded": embedded}))
            url = result.pop("url", None)
            result.setdefault("status", "playing")
            result["player"] = mode
            if embedded and url:
                result["stream_url"] = url
            return result
        from .playback import (DependencyError, play_magnet, play_stream)
        subtitle_urls = body.get("subtitle_urls") or ()
        try:
            if body.get("magnet"):
                session = play_magnet(
                    str(body["magnet"]),
                    file_index=int(body.get("file_index") or 0),
                    subtitle_urls=tuple(subtitle_urls),
                    embedded=embedded)
            elif isinstance(body.get("stream"), Mapping):
                session = play_stream(dict(body["stream"]),
                                      subtitle_urls=tuple(subtitle_urls),
                                      embedded=embedded)
            elif body.get("url"):
                session = play_stream({"url": str(body["url"])},
                                      subtitle_urls=tuple(subtitle_urls),
                                      embedded=embedded)
            else:
                raise ApiError(400, "magnet, stream, or url is required")
        except DependencyError as exc:
            raise ApiError(503, _human_error(str(exc))) from exc
        except ValueError as exc:
            raise ApiError(400, _human_error(str(exc))) from exc
        # One playback at a time: a new Putar replaces the old one
        # (its bridge/engine are released, not leaked).
        self.stop_playback()
        with self._lock:
            self._sessions.append(session)
        result = {"status": getattr(session, "status", "playing"),
                  "player": mode,
                  "subtitles": list(
                      getattr(session, "subtitle_urls", []) or [])}
        if embedded and result["status"] == "playing":
            result["stream_url"] = getattr(session, "url", None)
        return result

    def stop_playback(self) -> int:
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for session in sessions:
            try:
                session.stop()
            except Exception:
                pass
        return len(sessions)
