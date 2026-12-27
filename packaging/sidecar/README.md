# torra-server sidecar

The desktop shell displays the Torra web UI from
`http://127.0.0.1:8765/`; something has to serve it. That something
is this sidecar: the stdlib-only Python server (`torrent_player.cli
serve`) frozen into a single `torra-server` binary with PyInstaller
and bundled next to the Tauri app as an `externalBin`.

## Files

- `torra_server.py` — entry point. No arguments means `serve` on
  `127.0.0.1:8765`; `serve --port N` and the one-shot magnet CLI
  pass through to `torra`; `--help` exits 0 (smoke test).
- `torra-server.spec` — PyInstaller spec: onefile, console (logs to
  stdout), no UPX (breaks notarization, trips AV), explicit
  hidden imports for every `torrent_player` submodule.
- `build-sidecar.py` — runs PyInstaller and copies the result to
  `apps/desktop/src-tauri/binaries/torra-server-<target-triple>[.exe]`,
  the filename Tauri resolves `externalBin: ["binaries/torra-server"]`
  to, then smoke-tests it with `--help`.

## Build

PyInstaller cannot cross-compile — build on the target OS/arch
(the release workflow matrix does this per runner):

```sh
pip install "pyinstaller>=6,<7"
python packaging/sidecar/build-sidecar.py            # auto-detect triple
python packaging/sidecar/build-sidecar.py --triple x86_64-unknown-linux-gnu
```

Intermediate output lands in `packaging/sidecar/build/` and
`packaging/sidecar/dist/`; only the copy under `src-tauri/binaries/`
is consumed by Tauri. Neither should be committed.

## Limits

- **libtorrent and mpv are not frozen in.** They are native,
  platform-specific, and not reliably pip-installable. Catalog, UI,
  and API work from the sidecar alone; torrent playback still needs
  them installed on the user's machine and degrades with a clear
  error when absent.
- **The shell does not spawn the sidecar yet.** Bundling it is
  packaging groundwork; starting/stopping it from the Tauri app
  (and the matching capability permissions) is app work, out of
  scope here. Until then, run `torra-server` (or `torra serve`)
  manually before launching the desktop app.
- Onefile self-extraction adds a small startup cost and writes to a
  temp dir on each launch; acceptable for a long-lived server.
- macOS: the binary is signed as part of the app bundle in CI;
  the entitlements it needs live in `packaging/macos/entitlements.plist`.
