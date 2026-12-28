# Torra

**Torra** — a fast, lightweight streaming player with catalog, addons, and instant torrent playback, without
Electron and without transcoding.

Goal: playback starts in 1–3 s and never stalls again as long as
swarm speed exceeds the video bitrate. (Literal zero-buffer is
impossible: the first piece must arrive before the first frame.)

## Status (phase 4, honest)

| Phase | What | State |
| --- | --- | --- |
| 1 | Playback core: deadline piece scheduler, RAM piece store, HTTP range bridge, libtorrent + mpv adapters | Done, unit-tested with fakes |
| 2 | App layer: catalog browse/search, library + continue watching, addon protocol client/server, subtitles, settings, optional local accounts + sync, web UI + write API (stdlib-only Python, one JSON state file) | Done, unit-tested |
| 3 | Shells + packaging: Tauri 2 desktop shell (spawns/supervises the server, tray, `torra://` deep links), Android Media3 player shell, PyInstaller `torra-server` sidecar, tag-driven release workflow | Done in code/CI config; see limits below |
| 4 | Bundled runtime: pinned libtorrent/mpv vendor artifacts fetched + SHA-256-verified and frozen into the sidecar, plus runtime discovery that finds bundled copies before any system install | Done in code/workflow; **not yet proven end to end** from a real release bundle on each OS |

Phase 4 in detail:

- The release workflow runs `packaging/vendor/fetch-vendor.py`
  before building the sidecar. Artifacts are pinned in
  `packaging/vendor/manifest.json` (official URL + SHA-256 per
  platform; a hash mismatch fails the job, nothing is extracted).
  Windows and macOS bundle libtorrent **and** mpv; **Linux bundles
  libtorrent only** — no official standalone Linux mpv artifact
  exists to pin, so Linux still uses the system mpv
  (`sudo apt install mpv`).
- At runtime, playback discovers the dependencies bundled-first:
  `TORRA_MPV_PATH` / `TORRA_LIBTORRENT_PATH` overrides, then the
  PyInstaller bundle dir (`sys._MEIPASS`, including the frozen
  `vendor/mpv/` layout), then next to the executable/sidecar, and
  only then `PATH` / the system Python packages. A packaged build
  therefore needs no manual mpv/libtorrent install (except mpv on
  Linux). When nothing is found, the error says plainly that no
  bundled copy is present yet and gives the install command for
  the current OS.
- macOS caveat: the pinned vendor artifacts require **macOS 15+**
  even though the app bundle's `minimumSystemVersion` is 11.0. On
  macOS 11–14 the app can install, but bundled playback deps will
  not load; discovery then falls back to a system install if one
  exists.

Not proven yet (do not read the table above as "release-ready"):

- Real libtorrent + mpv playback from a release bundle has not
  been verified end to end on Windows/macOS/Linux hardware; the
  core tests run with fakes and need neither dependency.
- Signing/notarization paths are wired but have never run with
  real certificates (see *Signing* below).
- Icons are placeholders; there is no `package-lock.json` /
  `Cargo.lock` yet, so CI uses `npm install`, not `npm ci`.
- Android: the Media3 shell plays resolved stream URLs, but a
  magnet alone is not playable yet (no native torrent engine in
  the app) and nothing in the app starts the local web UI server
  yet — it displays a server you run elsewhere.
- Desktop is Windows x64, Linux x86_64 (built on Ubuntu 22.04),
  and macOS Apple Silicon only (`macos-latest` runners); Intel
  Macs and arm64 Linux get no build.

## Architecture

```
magnet ──> libtorrent ──> MemoryPieceStore (RAM, zero disk writes)
              ▲                    │
              │ deadlines          ▼
        PieceScheduler      RangeBridge (127.0.0.1 HTTP range server)
              ▲                    │
              └── demand ──────────┤
                                   ▼
                              mpv (hw decode, 150 MiB demuxer cache)
```

1. **PieceScheduler** (`torrent_player/scheduler.py`) — deadline
   scheduling: every piece gets the millisecond playback will need it;
   priority decays from 7 at the playhead to 2 at the buffer-window
   edge. Header/tail pieces (container headers, MKV cues) are fetched
   first. The window is adaptive: 60 s of video, doubled when the
   swarm is >2× bitrate; downloading throttles when the buffer is fat.
2. **RangeBridge** (`torrent_player/range_bridge.py`) — local HTTP
   server translating player range requests into piece demand. The
   player sees a slow local server, never an error, while pieces are
   fetched. Responses stream piece-by-piece so playback starts on the
   first piece, not the whole range. Seek = new demand = scheduler
   window reset.
3. **MemoryPieceStore** (`torrent_player/store.py`) — RAM-only piece
   cache, blocking reads, eviction behind the playhead.
4. **Adapters** (`torrent_player/adapters/`) — libtorrent
   (`set_piece_deadline` / `piece_priority`, sequential download) and
   mpv (`--hwdec=auto-safe`, big demuxer cache). Optional deps; the
   core has zero dependencies and is fully unit-tested without them.
   Both adapters locate their dependency through the bundled-first
   discovery in `torrent_player/playback.py` (`find_mpv()` /
   `load_libtorrent()`).

## Efficiency choices

- No transcoding when the codec is hardware-supported (the #1 cost).
- Zero-copy RAM pipeline; no disk writes unless the user saves.
- Deadline scheduling beats plain sequential: urgent pieces always
  win peer request slots.
- Adaptive window + throttle: absorb swarm variance, don't waste
  bandwidth once the buffer is fat.

## Usage

```sh
# Web UI + write API (no optional deps needed):
python3 -m torrent_player.cli serve [--port 8765]
                     [--state ~/.torra/state.json]

# Play a magnet end to end. In a packaged build the bundled
# libtorrent/mpv are found automatically (Linux: system mpv).
# From a source checkout, install them once, e.g. on Debian/Ubuntu:
sudo apt install python3-libtorrent mpv
python3 -m torrent_player.cli "magnet:?xt=urn:btih:..." [--file-index N]
                     [--subtitle URL ...]
```

Point discovery at specific copies without installing anything:

```sh
TORRA_MPV_PATH=/path/to/mpv            # binary, or dir containing it
TORRA_LIBTORRENT_PATH=/path/to/dir     # dir containing the libtorrent
                                       # package, the package dir
                                       # itself, or a module file
```

Without libtorrent/mpv the play path fails fast with a clear
`DependencyError` naming what is missing, noting that no bundled
copy is present, and giving the install command for this OS;
catalog, library, settings, addons, accounts, and subtitles work
regardless.

### Catalog & streams

The catalog is never empty out of the box. On first start Torra
seeds two public, key-free addons (removable in Settings; removal
is remembered): **Cinemeta** for movie/series metadata (poster,
IMDb rating, year, synopsis, popular rows, title search) and
**Torrentio** for torrent sources. Clicking a title opens its
detail page and immediately searches stream addons **by IMDb ID**
(the exact key torrent indexers match on, not the title text);
sources are listed with quality, seeders, and size, sorted by
seeders, and clicking one plays it through the normal playback
path. Series show an episode picker first.

Optionally, paste your own free **TMDB API key** in Settings to
make TMDB the metadata provider instead (trending rows, search,
poster/rating/synopsis, IMDb ID per title). TMDB has no keyless
tier -- its API answers 401 without a key -- so with the field
empty the keyless Cinemeta catalog above is used, and if TMDB
fails the catalog falls back to it with the error shown. There is
no free IMDb API; IMDb IDs come from the metadata provider.

### Write API (phase 2)

| Endpoint | Effect |
|---|---|
| `POST /api/library` `{item_id, favorite}` | add to library |
| `DELETE /api/library/{id}` | remove from library |
| `POST /api/progress` `{item_id, position_seconds, duration_seconds}` | record progress (>95% = finished) |
| `DELETE /api/progress/{id}` | clear progress |
| `GET/PUT /api/settings` | subtitle langs, buffer, hwdec, player, theme, `tmdb_api_key` |
| `GET /api/streams/{type}/{imdb_id}` | torrent sources for a title/episode, seeders-sorted |
| `GET/POST /api/addons`, `DELETE /api/addons/{id}` | install/remove addon by manifest URL (`torra://` install links accepted) |
| `GET /api/subtitles/{type}/{id}` | subtitles aggregated from installed addons |
| `POST /api/play` `{magnet\|stream\|url}` | start playback (503 when deps missing) |
| `POST /api/auth/register\|login\|logout`, `GET /api/auth/me` | optional local account |
| `GET/POST /api/sync` | export/import settings+addons bundle (no secrets) |

Writes are open while no account exists; once one is registered
they require the session token (`Authorization: Bearer` or cookie).
The player page reports progress to the server every 10 s, so
continue-watching survives across browsers/devices on the LAN.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Tests need no libtorrent/mpv: scheduler, range bridge, catalog,
addon protocol, state/accounts, playback orchestration (fake
engine/bridge/player), bundled-runtime discovery, subtitles, and
the write API end to end.

## Releasing

Releases are built by `.github/workflows/release.yml`. Per OS it
produces: Windows NSIS installer + WiX MSI, Linux `.deb` +
AppImage, macOS `.dmg` (Apple Silicon), Android release APK + AAB.
Each desktop bundle carries the PyInstaller `torra-server` sidecar
with the pinned vendor libtorrent/mpv frozen in (Linux: libtorrent
only, system mpv). Full packaging detail lives in
`packaging/README.md`.

### 1. Prepare the version

Bump the version everywhere and keep them in sync:
`apps/desktop/src-tauri/tauri.conf.json`,
`apps/desktop/package.json`, `apps/desktop/src-tauri/Cargo.toml`,
`pyproject.toml`, and `versionName`/`versionCode` in
`apps/android/app/build.gradle` (`versionCode` must increase for
every Play upload; it is not derived from the tag). Note the tree
currently has desktop/core at `0.1.0` while Android says
`versionName 0.2.0` / `versionCode 2` — decide the release version
and align them before tagging. The workflow's validate job fails
if the tag does not match `tauri.conf.json`.

Validate locally before tagging:

```sh
python3 -m unittest discover -s tests
python packaging/validate_packaging.py
python packaging/vendor/fetch-vendor.py --check   # manifest/dist sanity
```

### 2. Rehearse without publishing (`workflow_dispatch`)

Run the Release workflow manually — GitHub → Actions → Release →
*Run workflow*, or:

```sh
gh workflow run release.yml
```

This runs the same validate + desktop matrix + Android builds and
uploads everything as workflow artifacts, but skips the Release
job: nothing is published. Download the artifacts and smoke-test
the installers (install, launch, catalog loads, play a magnet)
before cutting a real tag. A rehearsal is also how the signing
paths get exercised once secrets exist.

### 3. Tag and publish

```sh
git tag v0.1.0            # must match tauri.conf.json version
git push origin v0.1.0
```

The tag triggers the same builds; when the desktop and Android
jobs pass, the Release job creates the GitHub Release for the tag
(generated notes) and attaches all bundles — or, if a release for
that tag already exists, re-uploads with `--clobber`. To fix a bad
release, prefer a new patch tag over moving a published tag.

### Signing (optional, secret-driven)

With no secrets every build still succeeds — unsigned. Users then
get SmartScreen (Windows) / Gatekeeper (macOS) warnings, and the
Android AAB cannot go to Play. Add repository secrets to sign:

| Platform | Secrets | Effect |
|---|---|---|
| Windows | `WINDOWS_CERTIFICATE_BASE64` (PFX, base64), `WINDOWS_CERTIFICATE_PASSWORD` | PFX imported on the runner, thumbprint injected; NSIS+MSI signed SHA-256 + timestamp. EV hardware tokens / Azure Trusted Signing are not supported by this path |
| macOS | `APPLE_CERTIFICATE_BASE64` (Developer ID .p12, base64), `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY` | App signed with hardened runtime + `packaging/macos/entitlements.plist` |
| macOS notarization | `APPLE_ID`, `APPLE_APP_PASSWORD`, `APPLE_TEAM_ID` (plus the signing secrets) | Tauri notarizes and staples the ticket |
| macOS keychain | `KEYCHAIN_PASSWORD` (optional) | Password for the throwaway CI keychain; a default is used when unset |
| Android | `ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, `ANDROID_KEY_PASSWORD` | Release APK/AAB signed with the upload key; without them outputs are unsigned |

Never commit a keystore, PFX, or .p12. The signing steps follow
the standard Tauri CI recipe but are **untested with real
certificates** — rehearse via `workflow_dispatch` after adding
secrets, before relying on a tag build.

### Release limits (honest list)

- No cross-building: each installer and sidecar is built on its
  own OS runner (Windows x64, Ubuntu 22.04 x86_64, macOS
  `macos-latest` Apple Silicon). No Intel Mac, no arm64 Linux, no
  `.rpm` in the matrix.
- Linux bundles libtorrent only; mpv must come from the distro.
  The `.deb` deliberately does not hard-depend on mpv.
- Bundled macOS vendor deps need macOS 15+ (see Status).
- Windows first install may need network for the WebView2
  download bootstrapper (Windows 11 ships WebView2).
- Placeholder icons, no lockfiles, Android Gradle wrapper jar not
  committed (CI installs Gradle 8.9), `versionCode` not
  auto-incremented.
- Android magnet playback and the in-app server are not there
  yet (see Status); the APK/AAB is a player/catalog shell.

## Roadmap

- Prove bundled playback end to end from release bundles on each
  OS; then real signing/notarization rehearsal
- Android native torrent engine (libtorrent via NDK/JNI) + in-app
  server
- Peer scoring / fast disconnect of slow peers
- Web-seed (HTTP) parallel fallback
- BitTorrent v2 hybrid magnets
- libmpv embedding + native UI (replace mpv subprocess)
- Seek-pattern prediction prefetch

## License

MIT
