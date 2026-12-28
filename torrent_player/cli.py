"""Torra CLI.

    torra <magnet> [--file-index N] [--subtitle URL ...]
        Play a magnet end to end (libtorrent -> range bridge -> mpv).
    torra serve [--host 127.0.0.1] [--port 8765] [--state PATH]
        Serve the web UI + write API with persisted state
        (library/progress/settings/addons/accounts in one JSON file;
        default ~/.torra/state.json).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _configure_stdio() -> None:
    """Make stdout/stderr replace unencodable characters.

    A legacy Windows console encoding (cp1252/cp437 and friends)
    cannot represent every character in a URL or state path;
    without this, printing one raises UnicodeEncodeError and kills
    the CLI.  Reconfiguring to errors="replace" keeps output
    flowing with a placeholder for anything unrepresentable.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="replace")
            except (ValueError, OSError):
                pass


def _safe_print(message="", *, file=None) -> None:
    """print() that never raises UnicodeEncodeError.

    Falls back to writing the message encoded with the stream's
    own encoding and errors="replace" when the stream rejects a
    character (e.g. a narrow console encoding that could not be
    reconfigured, or a captured stream in tests).
    """
    stream = sys.stdout if file is None else file
    try:
        print(message, file=stream)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "utf-8"
        data = (str(message) + "\n").encode(encoding, errors="replace")
        buffer = getattr(stream, "buffer", None)
        if buffer is not None:
            buffer.write(data)
            flush = getattr(buffer, "flush", None)
            if callable(flush):
                flush()
        else:
            stream.write(data.decode(encoding, errors="replace"))


def _play(args) -> int:
    from .playback import DependencyError, play_magnet
    try:
        session = play_magnet(args.magnet, file_index=args.file_index,
                              subtitle_urls=tuple(args.subtitle or ()))
    except DependencyError as exc:
        _safe_print(f"torra: {exc}", file=sys.stderr)
        return 2
    _safe_print(f"Memutar lewat {session.url} (Ctrl+C untuk berhenti)")
    try:
        session.wait()
    except KeyboardInterrupt:
        pass
    finally:
        session.stop()
    return 0


def _serve(args) -> int:
    from .addon_catalog import AddonCatalog, seed_default_addons
    from .state import TorraState
    from .webui import WebUIServer

    state_path = Path(args.state).expanduser()
    # One JSON file: catalog sections (library/continue_watching)
    # and state sections (settings/addons/accounts) preserve each
    # other on write.
    state = TorraState(state_path)
    seeded = seed_default_addons(state)
    for entry in seeded["installed"]:
        _safe_print(f"Addon bawaan terpasang: {entry['name']}")
    for failure in seeded["errors"]:
        _safe_print(f"Addon bawaan belum terpasang "
                    f"({failure['url']}): {failure['error']} "
                    f"-- dicoba lagi saat Torra berikutnya jalan",
                    file=sys.stderr)
    catalog = AddonCatalog(state, storage_path=state_path)
    server = WebUIServer(catalog, state=state,
                         host=args.host, port=args.port)
    _safe_print(f"Torra UI: {server.url} (state: {state_path}, "
                f"Ctrl+C untuk berhenti)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "serve":
        serve = argparse.ArgumentParser(prog="torra serve")
        serve.add_argument("--host", default="127.0.0.1")
        serve.add_argument("--port", type=int, default=8765)
        serve.add_argument("--state", default="~/.torra/state.json")
        return _serve(serve.parse_args(argv[1:]))
    ap = argparse.ArgumentParser(prog="torra")
    ap.add_argument("magnet", nargs="?",
                    help="magnet URI to play (or 'serve' for the web UI)")
    ap.add_argument("--file-index", type=int, default=0)
    ap.add_argument("--subtitle", action="append",
                    help="subtitle URL/file for mpv (repeatable)")
    args = ap.parse_args(argv)
    if not args.magnet:
        ap.print_help()
        return 2
    return _play(args)


if __name__ == "__main__":
    raise SystemExit(main())
