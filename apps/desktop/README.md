# Torra Desktop (Tauri 2)

Native desktop shell for Torra. It does **not** reimplement the UI: it
opens the local Torra web UI in a native window (WebView2 on Windows,
WKWebView on macOS, WebKitGTK on Linux), so the app stays small and
there is no Electron/Chromium bundle.

```
Torra core + local web UI  ── http://127.0.0.1:8765/ ──>  this shell (Tauri window)
```

## Status / honest limits of this scaffold

- The local web UI server is **not in this repo yet**. This shell
  expects something serving the Torra UI at `http://127.0.0.1:8765/`
  (override with `TORRA_UI_URL`). If nothing is listening there, the
  shell shows the bundled fallback page in `frontend/` with start-up
  instructions instead of a blank webview error.
- Playback is not wired into the shell yet: no Tauri IPC commands, no
  embedded libmpv/libtorrent. The web UI gets **no** Tauri IPC access
  (`src-tauri/capabilities/default.json` only grants `core:default` to
  the window itself). Add explicit permissions + a remote-URL scope
  there when a native bridge is introduced.
- Icons in `src-tauri/icons/` are generated placeholders — replace
  with real artwork before a public release.
- Code signing / notarization is **not** configured: Windows builds
  are unsigned, macOS builds are not notarized (Gatekeeper will warn).
  That needs certificates and CI secrets, a later step.
- There is no `package-lock.json` / `Cargo.lock` yet; the first
  `npm install` / `cargo build` generates them. Commit both once
  generated so CI becomes reproducible (and CI can switch to
  `npm ci`).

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

Start the Torra local web UI first (default
`http://127.0.0.1:8765/`), then:

```sh
cd apps/desktop
npm install
npm run dev        # = tauri dev
```

Point the shell at a UI on another host/port:

```sh
# Linux/macOS
TORRA_UI_URL=http://127.0.0.1:9000/ npm run dev

# Windows PowerShell
$env:TORRA_UI_URL = "http://127.0.0.1:9000/"; npm run dev
```

Note: `build.devUrl` in `src-tauri/tauri.conf.json` is the same
default address; there is intentionally no `beforeDevCommand`, because
the UI server is started by Torra itself, not by this shell.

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
├── package.json               # Tauri CLI (devDependency only)
├── frontend/index.html        # fallback page if the local UI is down
└── src-tauri/
    ├── Cargo.toml
    ├── build.rs
    ├── tauri.conf.json        # productName, identifier, bundle icons
    ├── capabilities/default.json
    ├── icons/                 # placeholder icons (png/ico/icns)
    └── src/main.rs            # opens TORRA_UI_URL (default 127.0.0.1:8765)
```
