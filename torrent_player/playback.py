"""Playback orchestration: magnet/stream -> engine -> bridge -> mpv.

Stdlib only.  The two heavy dependencies are optional and checked
explicitly, never assumed:

* ``libtorrent`` -- torrent engine.
* ``mpv`` -- the player process.

Both are discovered at runtime, bundled copies first, so a packaged
build needs no manual install once the binaries ship with the app:
``TORRA_MPV_PATH`` / ``TORRA_LIBTORRENT_PATH`` overrides, then the
PyInstaller bundle dir (``sys._MEIPASS``), then next to the
executable/sidecar, and only then ``PATH`` / the system Python
packages.  (The release bundles do not ship mpv/libtorrent binaries
yet; discovery is what will find them when they do, and the error
message says so plainly when no bundled copy is present.)

When a needed dependency is absent, :func:`play_magnet` /
:func:`play_stream` raise :class:`DependencyError` naming what is
missing and how to install it, instead of failing deep inside an
adapter.  Every moving part can be injected (``engine_factory``,
``bridge_factory``, ``player``) so the whole pipeline is testable
with fakes on a machine that has neither dependency -- injecting a
part also waives the dependency check for that part.

Default pipeline for a magnet::

    LibtorrentEngine(magnet, file_index)   # piece scheduler + store
        -> RangeBridge(engine.store)       # http://127.0.0.1:PORT/stream
        -> mpv play(url, [--sub-file=...]) # one --sub-file per subtitle

A background thread calls ``engine.pump()`` (if the engine has one)
to move finished pieces into the store while playback runs.
"""
from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

__all__ = [
    "DependencyError", "PlaybackSession",
    "check_dependencies", "find_mpv", "libtorrent_available",
    "load_libtorrent", "play_magnet", "play_stream",
]

# Explicit overrides for the bundled runtime dependencies.  Each may
# point at the binary/module itself or at a directory containing it.
MPV_PATH_ENV = "TORRA_MPV_PATH"
LIBTORRENT_PATH_ENV = "TORRA_LIBTORRENT_PATH"

# dependency name -> apt package that provides it (Linux only)
_APT_PACKAGES = {"libtorrent": "python3-libtorrent", "mpv": "mpv"}
# dependency name -> Homebrew formula that provides it (macOS only)
_BREW_PACKAGES = {"libtorrent": "libtorrent-rasterbar", "mpv": "mpv"}

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


# ------------------------------------------------------- runtime discovery
# Bundled copies win over system installs.  Search order for both
# dependencies: explicit env override, PyInstaller bundle dir
# (sys._MEIPASS), the executable/sidecar folder (plus a macOS
# .app's Resources sibling), then PATH / system packages.  The
# current working directory is deliberately never searched.
def _env_value(name: str, env) -> str | None:
    source = os.environ if env is None else env
    value = source.get(name)
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _bundled_roots() -> list[Path]:
    """Directories a packaged build would ship runtime deps in."""
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    executable = getattr(sys, "executable", None)
    if executable:
        # No resolve(): a symlinked launcher must still find the
        # binaries sitting next to the link (the sidecar layout).
        exe_dir = Path(executable).expanduser().absolute().parent
        roots.append(exe_dir)
        # macOS .app layout: Contents/MacOS/<exe> + Contents/Resources.
        roots.append(exe_dir.parent / "Resources")
    seen, unique = set(), []
    for root in roots:
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def _candidate_dirs(subdirs) -> list[Path]:
    dirs = []
    for root in _bundled_roots():
        dirs.append(root)
        dirs.extend(root / sub for sub in subdirs)
    seen, unique = set(), []
    for directory in dirs:
        key = os.path.normcase(str(directory))
        if key not in seen:
            seen.add(key)
            unique.append(directory)
    return unique


def _is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    if sys.platform.startswith("win"):
        return True  # the .exe name is the executability signal
    return os.access(path, os.X_OK)


def _mpv_names() -> tuple:
    return ("mpv.exe",) if sys.platform.startswith("win") else ("mpv",)


def _mpv_in(directory: Path) -> str | None:
    for name in _mpv_names():
        candidate = directory / name
        if _is_executable_file(candidate):
            return str(candidate)
    return None


def find_mpv(env=None) -> str | None:
    """Locate the mpv executable, bundled copies before ``PATH``.

    Order: ``TORRA_MPV_PATH`` (the binary itself, or a directory
    containing it), the PyInstaller bundle dir, next to the
    executable/sidecar (each also checked under ``bin/``,
    ``binaries/`` and ``mpv/``), then ``PATH``.  Returns the path
    as a string, or ``None`` when no mpv is found anywhere.  An
    override that points nowhere falls through to the bundled /
    ``PATH`` search instead of failing playback outright.
    """
    # TORRA_VENDOR_MPV is set by the sidecar's PyInstaller runtime
    # hook to the frozen vendor mpv; honor it after the explicit
    # user override.
    for env_name in (MPV_PATH_ENV, "TORRA_VENDOR_MPV"):
        override = _env_value(env_name, env)
        if not override:
            continue
        path = Path(override).expanduser()
        if _is_executable_file(path):
            return str(path)
        if path.is_dir():
            found = _mpv_in(path)
            if found:
                return found
    for directory in _candidate_dirs(
            ("bin", "binaries", "mpv", "vendor/mpv",
             "vendor/mpv/mpv.app/Contents/MacOS", "vendor")):
        found = _mpv_in(directory)
        if found:
            return found
    if env is not None and "PATH" not in env:
        return None  # an explicit env mapping is the whole world
    return shutil.which(
        "mpv", path=None if env is None else env.get("PATH"))


def _libtorrent_dirs(env) -> tuple[list[Path], Path | None]:
    """(search dirs, direct module file) for bundled libtorrent."""
    dirs: list[Path] = []
    module_file = None
    override = _env_value(LIBTORRENT_PATH_ENV, env)
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            module_file = path
        elif path.is_dir() and path.name == "libtorrent":
            dirs.append(path.parent)  # the package dir itself
        elif path.is_dir():
            dirs.append(path)
            dirs.extend(path / sub
                        for sub in ("bundled", "lib", "python"))
    dirs.extend(_candidate_dirs(
        ("bundled", "lib", "python", "vendor",
         "vendor/libtorrent-pkg")))
    seen, unique = set(), []
    for directory in dirs:
        key = os.path.normcase(str(directory))
        if key not in seen:
            seen.add(key)
            unique.append(directory)
    return unique, module_file


def _bundled_libtorrent_spec(env):
    """(spec, search dir) for a bundled libtorrent, without importing.

    ``search dir`` is ``None`` when the env override points straight
    at a module/extension file.
    """
    dirs, module_file = _libtorrent_dirs(env)
    if module_file is not None:
        spec = importlib.util.spec_from_file_location(
            "libtorrent", module_file)
        if spec is not None and spec.loader is not None:
            return spec, None
    existing = [str(d) for d in dirs if d.is_dir()]
    if existing:
        try:
            spec = importlib.machinery.PathFinder.find_spec(
                "libtorrent", existing)
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            locations = [Path(spec.origin)] if spec.origin else []
            locations.extend(
                Path(loc) for loc in
                (spec.submodule_search_locations or ()))
            matches = [directory for directory in dirs
                       if any(loc == directory
                              or directory in loc.parents
                              for loc in locations)]
            if matches:  # the most specific containing search dir
                return spec, max(matches, key=lambda d: len(str(d)))
            return spec, dirs[0]
    return None, None


def libtorrent_available(env=None) -> bool:
    """True when libtorrent is importable, bundled or system.

    Presence only -- nothing is imported, so a bundled binary that
    turns out to be broken still reports True here and fails with
    the real import error at load time (see :func:`load_libtorrent`).
    """
    if sys.modules.get("libtorrent") is not None:
        return True
    spec, _ = _bundled_libtorrent_spec(env)
    if spec is not None:
        return True
    try:
        return importlib.util.find_spec("libtorrent") is not None
    except (ImportError, ValueError):
        return False


# Last libtorrent import failure, for error messages; None on success.
_libtorrent_load_error: Exception | None = None


def load_libtorrent(env=None):
    """Import libtorrent, bundled copy first; ``None`` if unavailable.

    A bundled copy (env override / PyInstaller dir / next to the
    executable) is imported in preference to a system install.  If
    the bundled copy fails to import (wrong arch, missing shared
    library), the system install is tried before giving up, and
    the failure is remembered in ``_libtorrent_load_error`` for
    the caller's error message.
    """
    global _libtorrent_load_error
    loaded = sys.modules.get("libtorrent")
    if loaded is not None:
        return loaded
    spec, search_dir = _bundled_libtorrent_spec(env)
    if spec is not None:
        inserted = None
        try:
            if search_dir is not None:
                entry = str(search_dir)
                if entry not in sys.path:
                    sys.path.insert(0, entry)
                    inserted = entry
                module = importlib.import_module("libtorrent")
            else:
                module = importlib.util.module_from_spec(spec)
                sys.modules["libtorrent"] = module
                try:
                    spec.loader.exec_module(module)
                except BaseException:
                    sys.modules.pop("libtorrent", None)
                    raise
            _libtorrent_load_error = None
            return module
        except Exception as exc:  # broken bundled copy: fall through
            _libtorrent_load_error = exc
            if inserted is not None and inserted in sys.path:
                sys.path.remove(inserted)
            sys.modules.pop("libtorrent", None)
    try:
        module = importlib.import_module("libtorrent")
    except Exception as exc:
        if _libtorrent_load_error is None:
            _libtorrent_load_error = exc
        return None
    _libtorrent_load_error = None
    return module


def _bundled_missing_note(missing) -> str:
    """Say plainly that no bundled copy is present (yet)."""
    notes = []
    if "mpv" in missing:
        notes.append(
            "no bundled mpv copy is present yet (searched "
            f"{MPV_PATH_ENV}, the PyInstaller bundle dir, and next "
            "to the executable/sidecar before PATH)")
    if "libtorrent" in missing:
        notes.append(
            "no bundled libtorrent copy is present yet (searched "
            f"{LIBTORRENT_PATH_ENV}, the PyInstaller bundle dir, "
            "and next to the executable/sidecar before the system "
            "Python packages)")
    return "; ".join(notes)


def _install_hint(missing) -> str:
    """Install instructions for `missing`, suited to this OS.

    apt/sudo is only ever suggested on Linux; Windows and macOS get
    their own routes instead of a command that cannot work there.
    """
    missing = list(missing)
    if sys.platform.startswith("win"):
        hints = []
        if "libtorrent" in missing:
            hints.append("pip install libtorrent")
        if "mpv" in missing:
            hints.append("install mpv from https://mpv.io/installation/ "
                         "and add mpv.exe to PATH")
        hints.extend(f"install {name}" for name in missing
                     if name not in ("libtorrent", "mpv"))
        return "; ".join(hints)
    if sys.platform == "darwin":
        packages = " ".join(_BREW_PACKAGES.get(m, m) for m in missing)
        return f"brew install {packages}"
    if sys.platform.startswith("linux"):
        packages = " ".join(_APT_PACKAGES.get(m, m) for m in missing)
        return f"sudo apt install {packages}"
    hints = []
    if "libtorrent" in missing:
        hints.append("pip install libtorrent")
    if "mpv" in missing:
        hints.append("install mpv from https://mpv.io/installation/")
    hints.extend(f"install {name}" for name in missing
                 if name not in ("libtorrent", "mpv"))
    return "; ".join(hints)


class DependencyError(RuntimeError):
    """A required external dependency (libtorrent / mpv) is absent.

    ``missing`` is the list of absent dependency names, e.g.
    ``["libtorrent", "mpv"]``; the message names them and gives
    install instructions for the current operating system.
    """

    def __init__(self, missing):
        self.missing = list(missing)
        note = _bundled_missing_note(self.missing)
        super().__init__(
            "missing dependencies: " + ", ".join(self.missing)
            + (f" -- {note}" if note else "")
            + f" -- install with: {_install_hint(self.missing)}")


def check_dependencies() -> dict:
    """Report which optional playback dependencies are present.

    Bundled copies count: an mpv next to the executable/sidecar (or
    via ``TORRA_MPV_PATH``) and a libtorrent in a bundled directory
    (or via ``TORRA_LIBTORRENT_PATH``) report present exactly like
    system installs.  Returns ``{"libtorrent": bool, "mpv": bool}``.
    Never raises, and imports nothing.
    """
    return {
        "libtorrent": libtorrent_available(),
        "mpv": find_mpv() is not None,
    }


def _require(needed: list[str]) -> None:
    """Raise DependencyError if any of `needed` is absent."""
    if not needed:
        return
    deps = check_dependencies()
    missing = [name for name in needed if not deps.get(name)]
    if missing:
        raise DependencyError(missing)


class PlaybackSession:
    """One running (or external) playback.

    ``url`` is what the player was given (the range-bridge URL for
    torrents, the stream URL for direct streams, the page to open
    for external streams).  ``status`` is one of ``"playing"``,
    ``"external"`` (nothing launched; caller opens ``url``),
    ``"finished"`` (player exited on its own), or ``"stopped"``
    (after :meth:`stop`).  ``stop()`` is idempotent and releases
    the player process, the bridge, and the engine, in that order.
    """

    def __init__(self, url: str, status: str = "playing", *,
                 process=None, bridge=None, engine=None):
        self.url = url
        self._status = status
        self.process = process    # Popen-like, or None (external)
        self.bridge = bridge      # RangeBridge-like, or None
        self.engine = engine      # LibtorrentEngine-like, or None
        self.pump_error: Exception | None = None
        self.subtitle_urls: list = []
        self._pump_stop = threading.Event()
        self._pump_thread: threading.Thread | None = None
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def status(self) -> str:
        if self._status == "playing" and self.process is not None:
            poll = getattr(self.process, "poll", None)
            if callable(poll) and poll() is not None:
                return "finished"
        return self._status

    # -- pump thread -------------------------------------------------
    def _start_pump(self) -> None:
        pump = getattr(self.engine, "pump", None)
        if not callable(pump):
            return
        pump()  # prime once so first pieces land before mpv asks

        def _loop():
            while not self._pump_stop.wait(0.2):
                if self.status != "playing":
                    return
                try:
                    pump()
                except Exception as e:  # keep playback, note the error
                    self.pump_error = e
                    return

        self._pump_thread = threading.Thread(
            target=_loop, name="torra-pump", daemon=True)
        self._pump_thread.start()

    # -- lifecycle ---------------------------------------------------
    def wait(self, timeout: float | None = None) -> int | None:
        """Block until the player exits; then release resources.

        Returns the player's exit code.  External sessions (and
        players that returned no process handle) return None
        immediately.  With ``timeout`` seconds, returns None if the
        player is still running when it expires -- the session
        stays ``"playing"`` and nothing is released, so the caller
        may wait again or :meth:`stop`.  ``KeyboardInterrupt``
        stops the session and propagates (the CLI relies on this).
        """
        if self.process is None:
            return None
        try:
            code = self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        except KeyboardInterrupt:
            self.stop()
            raise
        if self._status == "playing":
            self._status = "finished"
        self._release()
        return code

    def stop(self) -> None:
        """Terminate the player and release bridge/engine. Idempotent."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        if self._status in ("playing", "external"):
            self._status = "stopped"
        proc, self.process = self.process, None
        if proc is not None:
            poll = getattr(proc, "poll", None)
            if not callable(poll) or poll() is None:
                terminate = getattr(proc, "terminate", None)
                if callable(terminate):
                    terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    kill = getattr(proc, "kill", None)
                    if callable(kill):
                        kill()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                except Exception:
                    pass
        self._release()

    def _release(self) -> None:
        self._pump_stop.set()
        thread, self._pump_thread = self._pump_thread, None
        if thread is not None and thread is not threading.current_thread() \
                and thread.is_alive():
            thread.join(timeout=2)
        bridge, self.bridge = self.bridge, None
        if bridge is not None:
            stop = getattr(bridge, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    pass
        engine, self.engine = self.engine, None
        if engine is not None:
            for name in ("close", "stop"):
                fn = getattr(engine, name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
                    break

    def __enter__(self) -> "PlaybackSession":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def _subtitle_args(subtitle_urls) -> list[str]:
    args = []
    for url in subtitle_urls or ():
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"subtitle url must be a non-empty string: "
                             f"{url!r}")
        args.append(f"--sub-file={url}")
    return args


def _launch_player(player, url: str, subtitle_urls):
    """Call the player (callable or object with .play) for `url`."""
    extra = _subtitle_args(subtitle_urls)
    if player is None:
        from .adapters.mpv_adapter import play as mpv_play
        return mpv_play(url, extra)
    play = getattr(player, "play", None)
    if callable(play):
        return play(url, extra)
    if callable(player):
        return player(url, extra)
    raise TypeError("player must be callable or have a play(url, extra) "
                    "method")


def play_magnet(magnet: str, file_index: int = 0, subtitle_urls=(), *,
                engine_factory=None, player=None, bridge_factory=None,
                wait: bool = False,
                embedded: bool = False) -> PlaybackSession:
    """Play one file of a magnet link through the range bridge.

    Defaults: ``LibtorrentEngine`` -> ``RangeBridge`` -> mpv with a
    ``--sub-file=<url>`` argument per entry in ``subtitle_urls``.
    Injecting ``engine_factory(magnet, file_index)``,
    ``bridge_factory(store)``, or ``player(url, extra_args)``
    replaces that stage (and waives its dependency check), which is
    how tests drive the pipeline end to end without libtorrent/mpv.

    Raises :class:`DependencyError` (before creating anything) when
    a non-injected stage's dependency is absent, and ``ValueError``
    for a malformed magnet or subtitle url.  With ``wait=True``,
    blocks until the player exits and resources are released.
    """
    if not isinstance(magnet, str) \
            or not magnet.startswith("magnet:?") \
            or "xt=urn:btih:" not in magnet:
        raise ValueError(f"not a magnet link: {magnet!r}")
    if isinstance(file_index, bool) or not isinstance(file_index, int) \
            or file_index < 0:
        raise ValueError(f"file_index must be an int >= 0: {file_index!r}")
    _subtitle_args(subtitle_urls)  # validate before creating anything

    needed = []
    if engine_factory is None:
        needed.append("libtorrent")
    if player is None and not embedded:
        # Embedded mode hands the bridge URL to the in-page HTML5
        # player; no external player process is launched (or needed).
        needed.append("mpv")
    _require(needed)

    if engine_factory is None:
        from .adapters.libtorrent_adapter import LibtorrentEngine
        engine_factory = LibtorrentEngine
    if bridge_factory is None:
        from .range_bridge import RangeBridge
        bridge_factory = RangeBridge

    engine = engine_factory(magnet, file_index)
    bridge = None
    session = None
    try:
        store = getattr(engine, "store", engine)
        bridge = bridge_factory(store)
        start = getattr(bridge, "start", None)
        url = start() if callable(start) else bridge.url
        session = PlaybackSession(url, "playing",
                                  bridge=bridge, engine=engine)
        session.subtitle_urls = list(subtitle_urls or ())
        session._start_pump()
        if not embedded:
            session.process = _launch_player(player, url,
                                             subtitle_urls)
    except BaseException:
        # Never leak a bridge/engine -- or the pump thread -- when a
        # later stage fails.  Release the original session: it owns
        # the pump thread, so releasing a fresh stand-in session
        # would leave that thread running against a closed engine.
        if session is not None:
            session.stop()
        else:
            PlaybackSession("", "stopped", bridge=bridge,
                            engine=engine)._release()
        raise
    if wait:
        session.wait()
    return session


def _stream_fields(stream) -> dict:
    """Normalize a Stream object or addon dict (camelCase or
    snake_case keys) into one field dict."""
    if isinstance(stream, dict):
        get = lambda *keys: next(  # noqa: E731
            (stream[k] for k in keys if stream.get(k) is not None), None)
        fields = {
            "url": get("url"),
            "info_hash": get("infoHash", "info_hash"),
            "file_idx": get("fileIdx", "file_idx"),
            "sources": get("sources") or [],
            "yt_id": get("ytId", "yt_id"),
            "external_url": get("externalUrl", "external_url"),
            "subtitles": get("subtitles") or [],
            "magnet_uri": None,
        }
    else:
        fields = {
            "url": getattr(stream, "url", None),
            "info_hash": getattr(stream, "info_hash", None),
            "file_idx": getattr(stream, "file_idx", None),
            "sources": getattr(stream, "sources", None) or [],
            "yt_id": getattr(stream, "yt_id", None),
            "external_url": getattr(stream, "external_url", None),
            "subtitles": getattr(stream, "subtitles", None) or [],
            "magnet_uri": getattr(stream, "magnet_uri", None),
        }
    sub_urls = []
    for sub in fields["subtitles"]:
        url = sub.get("url") if isinstance(sub, dict) \
            else getattr(sub, "url", None)
        if isinstance(url, str) and url.strip():
            sub_urls.append(url)
    fields["subtitle_urls"] = sub_urls
    return fields


def _magnet_from_fields(fields: dict) -> str:
    if fields["magnet_uri"]:
        return fields["magnet_uri"]
    parts = [f"magnet:?xt=urn:btih:{str(fields['info_hash']).lower()}"]
    for src in fields["sources"]:
        if isinstance(src, str) and src.startswith("tracker:"):
            parts.append("tr=" + urllib.parse.quote(
                src[len("tracker:"):], safe=""))
    return "&".join(parts)


def _require_http_url(url, what: str) -> str:
    if not isinstance(url, str) \
            or urllib.parse.urlsplit(url).scheme not in ("http", "https") \
            or not urllib.parse.urlsplit(url).netloc:
        raise ValueError(f"{what} must be an http(s) URL: {url!r}")
    return url


def play_stream(stream, **kw) -> PlaybackSession:
    """Play an addon :class:`~torrent_player.addons.Stream` or dict.

    Dispatch, in the same priority as ``Stream.kind``:

    * ``info_hash``/``infoHash`` -> magnet (trackers from
      ``sources``) via :func:`play_magnet`, ``file_idx`` honored.
    * ``url`` -> handed to the player directly (http(s) only).
    * ``external_url``/``externalUrl`` or ``yt_id``/``ytId`` ->
      nothing is launched; the returned session has
      ``status == "external"`` and ``url`` set for the caller to
      open (a YouTube watch URL for ``yt_id``).

    Subtitles embedded in the stream are merged after any
    ``subtitle_urls`` passed in ``kw``.  Other ``kw`` (``file_index``,
    ``engine_factory``, ``player``, ``bridge_factory``, ``wait``)
    are forwarded as in :func:`play_magnet`.
    """
    fields = _stream_fields(stream)
    subtitle_urls = list(kw.pop("subtitle_urls", ()) or ()) \
        + fields["subtitle_urls"]
    player = kw.get("player")
    wait = kw.pop("wait", False)
    embedded = bool(kw.get("embedded", False))

    if fields["info_hash"]:
        file_index = kw.pop("file_index", None)
        if file_index is None:
            file_index = fields["file_idx"] or 0
        return play_magnet(_magnet_from_fields(fields),
                           file_index=file_index,
                           subtitle_urls=subtitle_urls,
                           wait=wait, **kw)

    if fields["url"]:
        url = _require_http_url(fields["url"], "stream url")
        _subtitle_args(subtitle_urls)
        if player is None and not embedded:
            _require(["mpv"])
        session = PlaybackSession(url, "playing")
        session.subtitle_urls = list(subtitle_urls)
        if not embedded:
            session.process = _launch_player(player, url,
                                             subtitle_urls)
        if wait:
            session.wait()
        return session

    if fields["external_url"]:
        url = _require_http_url(fields["external_url"], "external_url")
        return PlaybackSession(url, "external")
    if fields["yt_id"]:
        if not _YT_ID.match(str(fields["yt_id"])):
            raise ValueError(f"invalid yt_id: {fields['yt_id']!r}")
        return PlaybackSession(
            f"https://www.youtube.com/watch?v={fields['yt_id']}",
            "external")
    raise ValueError("stream has no source "
                     "(url/infoHash/ytId/externalUrl)")
