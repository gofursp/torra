# macOS packaging (.dmg)

Config: `bundle.macOS` in `apps/desktop/src-tauri/tauri.conf.json`,
mirrored in `tauri.bundle.json` next to this file.

- **DMG**: 660x400 window, app icon left, Applications folder right
  (drag-to-install). No background image yet (placeholder icons are
  still in use; add `dmg.background` with real artwork later).
- **Minimum system**: macOS 11.0. The release matrix builds on
  `macos-latest` (Apple Silicon), so the `.app`/`.dmg` are arm64 only;
  Intel Macs are not covered (see `packaging/README.md`).
- **Entitlements**: `entitlements.plist` is wired via
  `bundle.macOS.entitlements`. It grants WKWebView JIT, the
  PyInstaller sidecar's library-loading needs, network client/server,
  and user-selected file access. The header comment in the plist
  explains each key. The app is not sandboxed.
- **Signing/notarization**: nothing is hardcoded. The release
  workflow imports a Developer ID `.p12` from secrets into a
  throwaway keychain and lets Tauri sign (`APPLE_SIGNING_IDENTITY`)
  and notarize (`APPLE_ID`, `APPLE_APP_PASSWORD`, `APPLE_TEAM_ID`).
  Without secrets the DMG is unsigned/unnotarized and Gatekeeper
  will warn (right-click → Open works around it for testing).

Local build (on a Mac, after building the sidecar):

```sh
python3 packaging/sidecar/build-sidecar.py
cd apps/desktop
npm install
npm run tauri build -- --bundles dmg \
  --config '{"bundle":{"externalBin":["binaries/torra-server"]}}'
```

Output: `apps/desktop/src-tauri/target/release/bundle/dmg/*.dmg`
(and the `.app` under `bundle/macos/`).
