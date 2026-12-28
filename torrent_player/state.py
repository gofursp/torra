"""Torra user state: settings, installed addons, and local accounts.

One JSON file holds this module's sections (``settings``, ``addons``,
``users``, ``sessions``) alongside foreign sections owned by other
modules -- notably ``library`` / ``continue_watching`` from
:mod:`torrent_player.catalog`, which may share the same file.  Every
save re-reads the file and replaces only this module's sections, then
writes atomically (temp file in the same directory, fsync,
``os.replace``), so foreign sections are never wiped and a crash
mid-write never corrupts the old state.  ``path=None`` keeps everything
in memory only.

Accounts are local-only: passwords are stored as PBKDF2-HMAC-SHA256
hashes with a per-user random salt (never plaintext), and session
tokens are stored only as their SHA-256 hash, so reading the state
file yields neither a password nor a usable token.  ``export_bundle``
contains settings + addons only -- no password hashes, no tokens --
and is safe to share or move between devices; ``import_bundle``
ignores any account material a bundle might (incorrectly) carry.

Typical use::

    state = TorraState("~/.torra/state.json")
    state.update_settings({"subtitle_langs": ["ind", "eng"],
                           "buffer_seconds": 90})
    state.install_addon("https://example.invalid/addon/manifest.json")
    state.register("gofur", "correct horse battery staple")
    token = state.login("gofur", "correct horse battery staple")
    state.user_for_token(token)      # {"username": "gofur"}
    bundle = state.export_bundle()   # settings + addons, no secrets
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, Optional

__all__ = ["TorraState", "DEFAULT_SETTINGS"]

_STORAGE_VERSION = 1
_OWN_SECTIONS = ("settings", "addons", "users", "sessions",
                 "defaults_seeded")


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


#: Settings used until the user changes them.  ``update_settings``
#: validates against exactly these keys; anything else is rejected.
DEFAULT_SETTINGS = {
    "subtitle_langs": ["ind", "eng"],
    "buffer_seconds": 60,
    "hwdec": True,
    "player": "embedded",  # embedded HTML5 player; "mpv" = external
    "theme": "dark",
    # Optional user TMDB API key; empty = keyless addon catalog.
    "tmdb_api_key": "",
}

_PBKDF2_ITERATIONS = 600_000  # OWASP recommendation for PBKDF2-HMAC-SHA256
_PBKDF2_ALGORITHM = "pbkdf2_sha256"


# ------------------------------------------------------------ validation
def _validate_setting(key: str, value):
    """Return the normalized value for one setting, or raise ValueError."""
    if key == "subtitle_langs":
        if not isinstance(value, list) or not all(
                isinstance(v, str) and v.strip() for v in value):
            raise ValueError(
                "subtitle_langs must be a list of non-empty strings")
        out: list[str] = []
        for lang in value:
            lang = lang.strip().lower()
            if lang not in out:
                out.append(lang)
        return out
    if key == "buffer_seconds":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("buffer_seconds must be an integer")
        if not 10 <= value <= 300:
            raise ValueError("buffer_seconds must be between 10 and 300")
        return value
    if key == "hwdec":
        if not isinstance(value, bool):
            raise ValueError("hwdec must be a boolean")
        return value
    if key == "tmdb_api_key":
        if not isinstance(value, str):
            raise ValueError("tmdb_api_key must be a string")
        return value.strip()
    if key == "player":
        if not isinstance(value, str) \
                or value.strip().lower() not in ("embedded", "mpv"):
            raise ValueError(
                'player must be "embedded" (in-page player, the '
                'default) or "mpv" (external player)')
        return value.strip().lower()
    if key == "theme":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("theme must be a non-empty string")
        return value.strip()
    raise ValueError(f"unknown setting {key!r}; valid settings are "
                     f"{sorted(DEFAULT_SETTINGS)}")


def _validate_settings(changes) -> dict:
    """Validate a (partial) settings dict; returns normalized values."""
    if not isinstance(changes, Mapping):
        raise ValueError("settings must be a dict")
    return {key: _validate_setting(key, value)
            for key, value in changes.items()}


def _settings_from_stored(raw) -> dict:
    """Stored settings over the defaults; invalid entries fall back.

    A hand-edited or older file must not brick startup, so each stored
    value is validated on its own and dropped if it no longer fits.
    """
    settings = copy.deepcopy(DEFAULT_SETTINGS)
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            if key in DEFAULT_SETTINGS:
                try:
                    settings[key] = _validate_setting(key, value)
                except ValueError:
                    pass
    return settings


# ---------------------------------------------------------------- addons
def _normalize_addon_urls(url: str) -> tuple[str, str]:
    """(base_url, manifest_url) from any install-link form.

    Accepts the addon root or its ``/manifest.json`` URL (the same
    normalization AddonClient applies; its install-link form is
    resolved by AddonClient itself before records are stored).
    """
    url = url.strip()
    if url.endswith("/manifest.json"):
        url = url[:-len("/manifest.json")]
    url = url.rstrip("/")
    if not url:
        raise ValueError("addon URL must not be empty")
    return url, url + "/manifest.json"


def _manifest_field(manifest, key: str) -> str:
    value = (manifest.get(key) if isinstance(manifest, Mapping)
             else getattr(manifest, key, None))
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"addon manifest has no valid {key!r} field: {value!r}")
    return value.strip()


def _addon_entry(manifest, url: str, client=None) -> dict:
    """The stored record for one installed addon (exactly five keys)."""
    base_url, manifest_url = _normalize_addon_urls(url)
    # Prefer the client's own normalization when it provides one (the
    # real AddonClient does); a fake client may not.
    client_base = getattr(client, "base_url", None)
    client_manifest = getattr(client, "manifest_url", None)
    if isinstance(client_base, str) and client_base.strip():
        base_url = client_base.rstrip("/")
    if isinstance(client_manifest, str) and client_manifest.strip():
        manifest_url = client_manifest.strip()
    else:
        manifest_url = base_url + "/manifest.json"
    return {
        "id": _manifest_field(manifest, "id"),
        "name": _manifest_field(manifest, "name"),
        "version": _manifest_field(manifest, "version"),
        "url": base_url,
        "manifest_url": manifest_url,
    }


def _validate_addon_entry(raw) -> dict:
    """Validate one addon record from a bundle / stored file."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"addon entry must be a dict, got "
                         f"{type(raw).__name__}")
    entry = {key: _manifest_field(raw, key)
             for key in ("id", "name", "version")}
    url = raw.get("url")
    manifest_url = raw.get("manifest_url")
    if isinstance(url, str) and url.strip():
        entry["url"], derived = _normalize_addon_urls(url)
        entry["manifest_url"] = (manifest_url.strip()
                                 if isinstance(manifest_url, str)
                                 and manifest_url.strip() else derived)
    elif isinstance(manifest_url, str) and manifest_url.strip():
        entry["url"], entry["manifest_url"] = _normalize_addon_urls(
            manifest_url)
    else:
        raise ValueError("addon entry needs a url or manifest_url")
    return entry


def _addons_from_stored(raw) -> list[dict]:
    addons: list[dict] = []
    if isinstance(raw, list):
        for item in raw:
            try:
                entry = _validate_addon_entry(item)
            except ValueError:
                continue  # one malformed record must not lose the rest
            _upsert_addon(addons, entry)
    return addons


def _upsert_addon(addons: list[dict], entry: dict) -> None:
    """Insert, or update in place when the id is already installed."""
    for index, existing in enumerate(addons):
        if existing["id"] == entry["id"]:
            addons[index] = entry
            return
    addons.append(entry)


# --------------------------------------------------------------- accounts
def _hash_password(password: str, salt: bytes,
                   iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=32)


def _token_key(token: str) -> str:
    """Sessions are keyed by the token's hash, never the token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _users_from_stored(raw) -> dict:
    users: dict = {}
    if isinstance(raw, Mapping):
        for key, record in raw.items():
            if not isinstance(record, Mapping):
                continue
            username = record.get("username")
            if not isinstance(username, str) or not username.strip():
                continue
            if not isinstance(record.get("password_hash"), str) \
                    or not isinstance(record.get("salt"), str):
                continue
            users[str(key)] = {
                "username": username,
                "algorithm": record.get("algorithm", _PBKDF2_ALGORITHM),
                "iterations": record.get("iterations",
                                         _PBKDF2_ITERATIONS),
                "salt": record["salt"],
                "password_hash": record["password_hash"],
                "created_at": record.get("created_at", 0.0),
            }
    return users


def _sessions_from_stored(raw) -> dict:
    sessions: dict = {}
    if isinstance(raw, Mapping):
        for key, record in raw.items():
            if isinstance(record, Mapping) and isinstance(
                    record.get("username"), str):
                sessions[str(key)] = {
                    "username": record["username"],
                    "created_at": record.get("created_at", 0.0),
                }
    return sessions


# ------------------------------------------------------------------ state
class TorraState:
    """Settings + installed addons + local accounts in one JSON file.

    ``path=None`` is in-memory only.  A missing/empty file starts from
    defaults; a corrupt file raises ``ValueError`` and is never
    overwritten.  Foreign sections in the file (``library``,
    ``continue_watching``, anything else) are preserved on every save,
    including ones written by another module after this instance was
    created.
    """

    def __init__(self, path=None):
        self.path: Optional[Path] = (
            Path(path).expanduser() if path is not None else None)
        self._lock = threading.RLock()
        self._signature: Optional[tuple] = None
        self._settings = copy.deepcopy(DEFAULT_SETTINGS)
        self._addons: list[dict] = []
        self._users: dict = {}
        self._sessions: dict = {}
        self._defaults_seeded = False
        self._load(self._read())

    # -- persistence --------------------------------------------------

    def _read(self) -> dict:
        if self.path is None:
            self._signature = None
            return {}
        try:
            # No exists() pre-check: the file can vanish (or a lock
            # can clear) between the check and the read, and an
            # inaccessible file must not masquerade as an empty one.
            text = _read_text_with_retry(self.path).strip()
        except FileNotFoundError:
            self._signature = None
            return {}
        self._signature = self._stat_signature()
        if not text:
            return {}
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"state file {self.path} is corrupt JSON ({exc}); "
                f"refusing to overwrite it") from exc
        if not isinstance(doc, dict):
            raise ValueError(
                f"state file {self.path} must contain a JSON object")
        return doc

    def _stat_signature(self) -> Optional[tuple]:
        try:
            stat = self.path.stat()
        except (OSError, AttributeError):
            return None
        # st_ctime_ns (creation time on Windows, inode-change time
        # on POSIX) changes when os.replace swaps in a new file,
        # even if size and mtime happen to match the old file.
        return (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns,
                stat.st_size)

    def _load(self, doc: dict) -> None:
        self._settings = _settings_from_stored(doc.get("settings"))
        self._addons = _addons_from_stored(doc.get("addons"))
        self._users = _users_from_stored(doc.get("users"))
        self._sessions = _sessions_from_stored(doc.get("sessions"))
        self._defaults_seeded = bool(doc.get("defaults_seeded"))

    def _refresh_if_changed(self) -> None:
        """Pick up writes from another instance/process sharing the file.

        All mutations persist immediately, so reloading when the file
        changed underneath us cannot lose this instance's own writes --
        it only stops a stale instance from clobbering a fresher one.
        """
        if self.path is None:
            return
        if self._stat_signature() != self._signature:
            self._load(self._read())

    def _save(self) -> None:
        """Persist our sections, preserving every foreign section."""
        if self.path is None:
            return
        doc = self._read()  # freshest foreign sections; may raise
        doc.setdefault("version", _STORAGE_VERSION)
        doc["settings"] = copy.deepcopy(self._settings)
        doc["addons"] = copy.deepcopy(self._addons)
        doc["users"] = copy.deepcopy(self._users)
        doc["sessions"] = copy.deepcopy(self._sessions)
        doc["defaults_seeded"] = self._defaults_seeded
        self._write_atomic(doc)
        self._signature = self._stat_signature()

    def _write_atomic(self, doc: dict) -> None:
        assert self.path is not None
        parent = self.path.parent
        _mkdir_with_retry(parent)
        fd, tmp_name = _with_permission_retry(lambda: tempfile.mkstemp(
            dir=str(parent), prefix=self.path.name + ".", suffix=".tmp"))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2,
                          sort_keys=True)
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

    # -- settings -----------------------------------------------------

    @property
    def settings(self) -> dict:
        """A copy of the current settings (mutating it changes nothing)."""
        with self._lock:
            self._refresh_if_changed()
            return copy.deepcopy(self._settings)

    def update_settings(self, changes: dict) -> dict:
        """Validate and apply a partial settings update.

        Keys: ``subtitle_langs`` (list[str]), ``buffer_seconds``
        (int 10-300), ``hwdec`` (bool), ``player`` (str), ``theme``
        (str).  Unknown keys and invalid values raise ``ValueError``
        and leave the settings untouched.  Returns the full,
        validated settings.
        """
        validated = _validate_settings(changes)
        with self._lock:
            self._refresh_if_changed()
            self._settings.update(validated)
            self._save()
            return copy.deepcopy(self._settings)

    # -- addons -------------------------------------------------------

    def addons(self) -> list[dict]:
        """Installed addons (copies): id/name/version/url/manifest_url."""
        with self._lock:
            self._refresh_if_changed()
            return copy.deepcopy(self._addons)

    def install_addon(self, url: str,
                      client_factory: Optional[Callable] = None) -> dict:
        """Install (or update) the addon at ``url``; returns its record.

        The manifest is fetched through
        :class:`torrent_player.addons.AddonClient` unless
        ``client_factory`` is given, in which case
        ``client_factory(url)`` must return a client whose
        ``manifest()`` yields a Manifest or manifest dict (tests inject
        a fake this way).  Re-installing an addon with the same
        manifest id updates the existing entry instead of duplicating
        it.  Fetch/validation failures propagate and store nothing.
        """
        if not isinstance(url, str) or not url.strip():
            raise ValueError("addon URL must be a non-empty string")
        url = url.strip()
        if client_factory is None:
            from torrent_player.addons import AddonClient
            client_factory = AddonClient
        client = client_factory(url)
        manifest = client.manifest()
        entry = _addon_entry(manifest, url, client)
        with self._lock:
            self._refresh_if_changed()
            _upsert_addon(self._addons, entry)
            self._save()
            return dict(entry)

    def remove_addon(self, id_or_url: str) -> bool:
        """Remove by manifest id, base URL, or manifest URL.

        A trailing slash on the URL is accepted too.
        Returns True when an addon was actually removed.
        """
        if not isinstance(id_or_url, str) or not id_or_url.strip():
            return False
        needle = id_or_url.strip()
        try:
            base_url, manifest_url = _normalize_addon_urls(needle)
        except ValueError:
            base_url = manifest_url = needle
        with self._lock:
            self._refresh_if_changed()
            kept = [a for a in self._addons
                    if a["id"] != needle
                    and a["url"] not in (needle, base_url)
                    and a["manifest_url"] not in (needle, manifest_url)]
            if len(kept) == len(self._addons):
                return False
            self._addons = kept
            self._save()
            return True

    @property
    def defaults_seeded(self) -> bool:
        """True once the bundled default addons have been seeded.

        Persisted so a user who removes every default addon is not
        re-seeded on the next start: removal is a real choice.
        """
        with self._lock:
            self._refresh_if_changed()
            return self._defaults_seeded

    def mark_defaults_seeded(self) -> None:
        with self._lock:
            self._refresh_if_changed()
            if not self._defaults_seeded:
                self._defaults_seeded = True
                self._save()

    # -- accounts -----------------------------------------------------

    def has_users(self) -> bool:
        """True once at least one account exists (auth can be required)."""
        with self._lock:
            self._refresh_if_changed()
            return bool(self._users)

    def register(self, username: str, password: str) -> dict:
        """Create a local account; returns ``{"username": ...}``.

        Usernames are unique case-insensitively (display case is kept).
        Only a salted PBKDF2 hash of the password is stored.
        """
        if not isinstance(username, str) or not username.strip():
            raise ValueError("username must be a non-empty string")
        if not isinstance(password, str) or not password:
            raise ValueError("password must be a non-empty string")
        username = username.strip()
        salt = secrets.token_bytes(16)
        record = {
            "username": username,
            "algorithm": _PBKDF2_ALGORITHM,
            "iterations": _PBKDF2_ITERATIONS,
            "salt": salt.hex(),
            "password_hash": _hash_password(
                password, salt, _PBKDF2_ITERATIONS).hex(),
            "created_at": time.time(),
        }
        with self._lock:
            self._refresh_if_changed()
            key = username.casefold()
            if key in self._users:
                raise ValueError(f"username {username!r} is already taken")
            self._users[key] = record
            self._save()
            return {"username": username}

    def login(self, username: str, password: str) -> str:
        """Verify credentials and return a new session token.

        Unknown username and wrong password raise the same
        ``ValueError``.  Only the token's SHA-256 hash is stored, so
        the session survives a reload without the file ever containing
        a usable token.
        """
        if not isinstance(username, str) or not isinstance(password, str):
            raise ValueError("invalid username or password")
        with self._lock:
            self._refresh_if_changed()
            record = self._users.get(username.strip().casefold())
            if record is None:
                # Same PBKDF2 cost as a real check: no timing oracle
                # for which usernames exist.
                _hash_password(password, b"\x00" * 16,
                               _PBKDF2_ITERATIONS)
                raise ValueError("invalid username or password")
            try:
                salt = bytes.fromhex(record["salt"])
                iterations = int(record["iterations"])
                expected = bytes.fromhex(record["password_hash"])
            except (ValueError, TypeError):
                raise ValueError("invalid username or password") from None
            actual = _hash_password(password, salt, iterations)
            if not hmac.compare_digest(actual, expected):
                raise ValueError("invalid username or password")
            token = secrets.token_urlsafe(32)
            self._sessions[_token_key(token)] = {
                "username": record["username"],
                "created_at": time.time(),
            }
            self._save()
            return token

    def logout(self, token: str) -> bool:
        """Invalidate a session token; True if one was active."""
        if not isinstance(token, str) or not token:
            return False
        with self._lock:
            self._refresh_if_changed()
            if self._sessions.pop(_token_key(token), None) is None:
                return False
            self._save()
            return True

    def user_for_token(self, token: str) -> Optional[dict]:
        """``{"username": ...}`` for a live session token, else None."""
        if not isinstance(token, str) or not token:
            return None
        with self._lock:
            self._refresh_if_changed()
            session = self._sessions.get(_token_key(token))
            if session is None:
                return None
            return {"username": session["username"]}

    # -- bundle -------------------------------------------------------

    def export_bundle(self) -> dict:
        """Settings + addons for backup/transfer.  No secrets, ever:
        no password hashes, no session tokens, no account data."""
        with self._lock:
            self._refresh_if_changed()
            return {
                "settings": copy.deepcopy(self._settings),
                "addons": copy.deepcopy(self._addons),
            }

    def import_bundle(self, bundle: dict, merge: bool = True) -> dict:
        """Apply a bundle from :meth:`export_bundle`; returns the result.

        ``merge=True`` (default) overlays the bundle's settings and
        upserts its addons by id, keeping everything else.
        ``merge=False`` replaces settings (missing keys return to
        defaults) and the addon list wholesale.  Accounts and sessions
        are never touched, and any account material inside the bundle
        is ignored.  An invalid bundle raises ``ValueError`` and
        changes nothing.
        """
        if not isinstance(bundle, Mapping):
            raise ValueError("bundle must be a dict")
        # Validate everything before mutating anything.
        settings = _validate_settings(bundle.get("settings") or {})
        raw_addons = bundle.get("addons") or []
        if not isinstance(raw_addons, list):
            raise ValueError("bundle addons must be a list")
        addons: list[dict] = []
        for item in raw_addons:
            _upsert_addon(addons, _validate_addon_entry(item))
        with self._lock:
            self._refresh_if_changed()
            if merge:
                self._settings.update(settings)
                for entry in addons:
                    _upsert_addon(self._addons, entry)
            else:
                self._settings = {**copy.deepcopy(DEFAULT_SETTINGS),
                                  **settings}
                self._addons = addons
            self._save()
            return self.export_bundle()
