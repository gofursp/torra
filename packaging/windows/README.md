# Windows packaging (NSIS + WiX/MSI)

Config: `bundle.windows` in `apps/desktop/src-tauri/tauri.conf.json`,
mirrored in `tauri.bundle.json` next to this file.

- **NSIS** (`.exe`): per-user install (`installMode: currentUser`, no
  admin prompt, installs under `%LOCALAPPDATA%`), LZMA compression,
  English only, no language selector, Start Menu folder `Torra`.
  `nsis-hooks.nsh` is wired via `installerHooks`: it creates
  `%USERPROFILE%\.torra` on install and kills a running
  `torra-server.exe` before uninstall so the sidecar binary is not
  locked. User state in `.torra` survives uninstall on purpose.
- **WiX** (`.msi`): `en-US`, downgrades refused (`bundle.windows.allowDowngrades: false`),
  WebView2 bootstrapper included via `webviewInstallMode`. `wix-fragment.wxs` is an
  unwired template for future MSI extras; its header explains how to
  wire it. Do not reference it while its component group is empty —
  that is invalid WiX.
- **WebView2**: `downloadBootstrapper`, silent. Windows 11 ships the
  runtime; older machines download it during install (needs network).
  Switch to `embedBootstrapper`/`offlineInstaller` if offline install
  ever matters more than installer size.
- **Signing**: `digestAlgorithm: sha256` + a timestamp URL are set in
  config; the certificate thumbprint is injected by the release
  workflow from the `WINDOWS_CERTIFICATE_BASE64` /
  `WINDOWS_CERTIFICATE_PASSWORD` secrets. Unsigned builds trigger
  SmartScreen warnings. EV hardware-token certs and Azure Trusted
  Signing need a different signing command and are not wired.

Local build (on Windows, after building the sidecar):

```powershell
python packaging\sidecar\build-sidecar.py
cd apps\desktop
npm install
npm run tauri build -- --bundles nsis,msi --config '{"bundle":{"externalBin":["binaries/torra-server"]}}'
```

Outputs: `apps/desktop/src-tauri/target/release/bundle/nsis/*.exe`
and `.../bundle/msi/*.msi`.
