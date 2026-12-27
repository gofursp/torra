# Torra Desktop (Tauri 2)

Native desktop shell for Torra. It does **not** reimplement the UI: it
spawns and supervises the local Torra server (`torra serve`) and opens
its web UI in a native window (WebView2 on Windows, WKWebView on macOS,
WebKitGTK on Linux), so the app stays small and there is no
Electron/Chromium bundle.

```
this shell ── spawn/supervise ──> torra serve ── http://127.0.0.1:8765/
     │                                                        │
     └────────────── native window (Tauri webview) <──────────┘
     └─ system tray · torra:// deep links · single instance
```

## What the shell does

- **Finds and starts the server.** On launch it looks for a server
  command, in this order:
  1. `TORRA_SERVER_CMD` environment override (see below);
  2. a `torra` / `torra-server` binary next to the app executable
     (the sidecar layout, also checked in `binaries/` and the bundle
     resource dir);
  3. `torra` / `torra-server` on `PATH` (e.g. the pip-installed CLI);
  4. `python -m torrent_player.cli serve` (`python3`, then `python`;
     `py -3` on Windows), but only when that module is actually
     importable — in a dev checkout the repo root is found by walking up
     from the executable and put on `PYTHONPATH`.

  Each candidate is run as `… serve --host 127.0.0.1 --port 8765`. If a
  candidate exits before answering, the next candidate is tried.
- **Waits for readiness with a timeout** (default 30 s,
  `TORRA_SERVER_TIMEOUT_SECS`). While waiting, the window shows the
  bundled fallback page (`frontend/index.html`) with live status and a
  *Restart server* button; once the server answers HTTP with Torra
  content, the window navigates to the web UI. If another program owns
  the port, the shell says so instead of crash-looping on bind errors.
- **Already-running server:** if Torra is already listening (you started
  `torra serve` yourself), the shell uses it and never kills it. If it
  later dies, the shell starts its own.
- **Supervision:** a server the shell spawned is restarted when it
  crashes — up to `TORRA_SERVER_MAX_RESTARTS` times (default 5) with
  1 s → 15 s backoff; a run of 60 s+ earns a fresh budget. After the
  budget is exhausted the window returns to the fallback page with the
  error and log path.
- **Clean shutdown:** tray *Quit*, closing the window (when
  close-to-tray is off), app exit, and Ctrl+C/SIGTERM in a terminal all
  stop the spawned server (SIGTERM to its process group on Unix,
  `taskkill /T` on Windows, force-kill after 5 s). Server stdout/stderr
  go to `torra-server.log` in the app log directory.
- **System tray:** *Show Torra*, *Hide window*, *Restart server*,
  *Quit Torra*. Left-clicking the tray icon toggles the window
  (right-click for the menu; on macOS the menu opens on left click by
  platform convention). Needs the `tray-icon` Tauri feature (enabled in
  `Cargo.toml`); on Linux the .deb depends on
  `libayatana-appindicator3-1`.
- **Close to tray (optional):** closing the window hides it to the tray
  instead of quitting — default **on**, but only while a tray icon
  actually exists. Turn it off with `TORRA_CLOSE_TO_TRAY=0` or
  `"closeToTray": false` in the config file.
- **Deep links + single instance:** `torra://…` URLs (registered via
  `plugins.deep-link` in `tauri.conf.json`, plus runtime registration on
  Windows/Linux) focus the existing window — a second launch never
  starts a second shell/server — and are forwarded to the web UI as
  `?deeplink=<url-encoded>` query **and** `#deeplink=<url-encoded>`
  hash, plus a `torra:deeplink` `CustomEvent` whose `detail` is the raw
  URL. A link that arrives before the UI loads is applied to the first
  navigation. The UI side only has to read the query/hash or listen for
  the event; routing semantics of the link itself are the UI's business.
- **IPC boundary:** the web UI (a remote URL) gets **no** Tauri IPC
  access (`src-tauri/capabilities/default.json` grants only
  `core:default`, with no remote scope). Only the bundled fallback page
  may call the shell's `restart_server` / `server_status` commands
  (`app.withGlobalTauri` is on so it needs no JS bundler).

## Configuration

Environment variables win over the config file
(`config.json` in the app config directory, or the file named by
`TORRA_DESKTOP_CONFIG`; keys `uiUrl`, `manageServer`, `closeToTray`,
`maxRestarts`, `serverTimeoutSecs`).

| Variable | Default | Meaning |
| --- | --- | --- |
| `TORRA_UI_URL` | `http://127.0.0.1:8765/` | Web UI address. Host/port are also passed to the spawned server as `--host`/`--port`. |
| `TORRA_MANAGE_SERVER` | on for loopback URLs, off for remote | `0` = attach only, never spawn (start `torra serve` yourself; tray *Restart server* then just re-checks/reloads). |
| `TORRA_SERVER_CMD` | — | Full server command, e.g. `python3 -m torrent_player.cli serve`. `--host`/`--port` are appended (a bare `torra` binary or `-m torrent_player.cli` also gets `serve` inserted). Quote paths with spaces. |
| `TORRA_SERVER_CMD_EXACT` | off | `1` = run `TORRA_SERVER_CMD` exactly as given, append nothing. |
| `TORRA_PYTHON` | `python3`/`python`/`py` | Interpreter for the python fallback. |
| `TORRA_SERVER_TIMEOUT_SECS` | `30` | Readiness wait per spawn attempt. |
| `TORRA_SERVER_MAX_RESTARTS` | `5` | Crash-restart budget before giving up. |
| `TORRA_CLOSE_TO_TRAY` | on | `0` = closing the window quits (and stops the server). |
| `TORRA_DESKTOP_CONFIG` | app config dir `config.json` | Path to an alternate config file. |

## Sidecar packaging (optional)

The default bundle ships **no** server binary: the shell finds one next
to the app, on `PATH`, or via python, as above. To ship a self-contained
app, freeze the server into a single binary (e.g. with PyInstaller) and
place it at:

```
src-tauri/binaries/torra-server-<target-triple>[.exe]
# e.g. torra-server-x86_64-unknown-linux-gnu
#      torra-server-aarch64-apple-darwin
#      torra-server-x86_64-pc-windows-msvc.exe
```

then build with the overlay config, which adds
`bundle.externalBin: ["binaries/torra-server"]` so Tauri installs it
next to the app executable where the shell looks first:

```sh
npm run build:sidecar   # = tauri build --config src-tauri/tauri.sidecar.conf.json
```

`externalBin` is deliberately **not** in the main `tauri.conf.json`:
Tauri fails every build while the sidecar file is absent, which would
break plain `npm run build` / CI compile checks. Sidecar binaries are
git-ignored build inputs, never committed. No `bundle.resources` are
needed today (the fallback page is `build.frontendDist`).

## Status / honest limits

- Icons in `src-tauri/icons/` are generated placeholders — replace with
  real artwork before a public release.
- Code signing / notarization is **not** configured here: Windows
  builds are unsigned, macOS builds are not notarized (Gatekeeper will
  warn). That needs certificates and CI secrets, a later step.
- There is no `package-lock.json` / `Cargo.lock` yet; the first
  `npm install` / `cargo build` generates them. Commit both once
  generated so CI becomes reproducible (and CI can switch to `npm ci`).
- Deep-link registration on Linux depends on the desktop environment
  honouring the installed `.desktop` handler (AppImage users may need
  to register it once); Windows/macOS register from the installer/bundle.

## Prerequisites

All platforms: [Rust](https://rustup.rs/) (stable) and
[Node.js](https://nodejs.org/) 20+ (only for the Tauri CLI).

### Windows

- Microsoft C++ Build Tools (Visual Studio Installer → "Desktop
  development with C++").
- WebView2 runtime (preinstalled on Windows 11; on Windows 10 install
  the Evergreen runtime from Microsoft).

### macOS

- Xcode Command Line Tools: `xcode-select --install`
- For a universal binary later: `rustup target add aarch64-apple-darwin x86_64-apple-darwin`
  and build with `--target universal-apple-darwin`.

### Linux (Debian/Ubuntu)

```sh
sudo apt update
sudo apt install -y libwebkit2gtk-4.1-dev build-essential curl wget file \
  libxdo-dev libssl-dev libayatana-appindicator3-dev librsvg2-dev
```

## Run in development

The shell starts the server itself, so from a repo checkout (python
fallback finds `torrent_player` by walking up from the dev binary):

```sh
cd apps/desktop
npm install
npm run dev        # = tauri dev
```

There is intentionally no `build.devUrl` / `beforeDevCommand`: the
window must show the bundled fallback page while the server starts, and
the supervisor navigates to `http://127.0.0.1:8765/` when it is ready.
Point the shell at another host/port (the spawned server follows):

```sh
# Linux/macOS
TORRA_UI_URL=http://127.0.0.1:9000/ npm run dev

# Windows PowerShell
$env:TORRA_UI_URL = "http://127.0.0.1:9000/"; npm run dev
```

## Build a release

```sh
cd apps/desktop
npm install
npm run build      # = tauri build (compile + bundle installers)
```

Outputs land in `src-tauri/target/release/`:

| Platform | Binary | Installers (`bundle/`) |
| --- | --- | --- |
| Windows | `torra-desktop.exe` | `bundle/nsis/*.exe`, `bundle/msi/*.msi` |
| macOS | `torra-desktop` | `bundle/macos/Torra.app`, `bundle/dmg/*.dmg` |
| Linux | `torra-desktop` | `bundle/deb/*.deb`, `bundle/appimage/*.AppImage`, `bundle/rpm/*.rpm` |

Compile-only check without bundling (what CI does):

```sh
npm run tauri build -- --no-bundle
```

You cannot cross-build installers from one OS for the others in any
supported way — build each platform on that platform (or use the CI
matrix in `.github/workflows/ci.yml`, which compiles on
Windows/macOS/Linux runners).

## Layout

```
apps/desktop/
├── package.json                  # Tauri CLI (devDependency only)
├── frontend/index.html           # fallback page while the server starts/fails
└── src-tauri/
    ├── Cargo.toml                # tray-icon feature, deep-link + single-instance plugins
    ├── build.rs
    ├── tauri.conf.json           # productName, identifier, bundle, deep-link scheme
    ├── tauri.sidecar.conf.json   # overlay: bundle.externalBin (sidecar builds only)
    ├── binaries/                 # sidecar drop zone (git-ignored, .gitkeep only)
    ├── capabilities/default.json # local fallback page only; web UI gets no IPC
    ├── icons/                    # placeholder icons (png/ico/icns)
    └── src/main.rs               # server discovery/spawn/supervision, tray, deep links
```
