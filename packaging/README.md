# Torra packaging & release

How Torra is bundled for Windows, Linux, macOS, and Android, and how a
release is cut. App code lives elsewhere; this directory is config,
scripts, and documentation only.

## Layout

```
packaging/
├── README.md                  this file
├── validate_packaging.py      syntax/consistency checks (CI + local)
├── windows/
│   ├── tauri.bundle.json      NSIS + WiX bundle fragment (mirror, see below)
│   ├── nsis-hooks.nsh         installer hooks (wired in tauri.conf.json)
│   ├── wix-fragment.wxs       WiX fragment TEMPLATE (not wired yet)
│   └── README.md
├── linux/
│   ├── tauri.bundle.json      deb + AppImage bundle fragment (mirror)
│   └── README.md
├── macos/
│   ├── tauri.bundle.json      dmg bundle fragment (mirror)
│   ├── entitlements.plist     hardened-runtime entitlements (wired)
│   └── README.md
└── sidecar/
    ├── torra_server.py        entry point of the torra-server binary
    ├── torra-server.spec      PyInstaller spec (onefile, console)
    ├── build-sidecar.py       build + place binary for Tauri externalBin
    └── README.md
.github/workflows/release.yml  tag v* -> matrix build -> GitHub Release
```

## Where the bundle config actually lives

The canonical bundle configuration is the `bundle` section of
`apps/desktop/src-tauri/tauri.conf.json` (publisher, icons, NSIS/WiX,
deb/AppImage, dmg, entitlements path, NSIS hooks path). The
`packaging/<os>/tauri.bundle.json` files mirror each OS section so the
per-OS config is reviewable in one place; `validate_packaging.py`
fails if a mirror drifts from `tauri.conf.json`. Edit both, or edit
`tauri.conf.json` and copy the section into the mirror.

One deliberate exception: `bundle.externalBin` (the `torra-server`
sidecar) is **not** in `tauri.conf.json`. Tauri fails the build when
the sidecar binary is missing, which would break plain local builds
and the compile-only CI. The release workflow builds the sidecar
first, then injects it:

```sh
npm run tauri build -- --bundles deb,appimage \
  --config '{"bundle":{"externalBin":["binaries/torra-server"]}}'
```

For a local release-style build, do the same: run
`python packaging/sidecar/build-sidecar.py`, then the command above
with your OS bundle list (`nsis,msi` / `deb,appimage` / `dmg`).

## Cutting a release

1. Bump the version everywhere it appears and keep them equal:
   `apps/desktop/src-tauri/tauri.conf.json`, `apps/desktop/package.json`,
   `apps/desktop/src-tauri/Cargo.toml`, `pyproject.toml`, and
   `versionName`/`versionCode` in `apps/android/app/build.gradle`.
   The workflow's validate job fails if the tag does not match
   `tauri.conf.json`.
2. Tag and push: `git tag v0.1.0 && git push origin v0.1.0`.
3. `.github/workflows/release.yml` builds desktop bundles on
   Windows/Linux/macOS runners, the Android APK+AAB, uploads all of
   it as workflow artifacts, and attaches the files to a GitHub
   Release for the tag (created with generated notes, or updated
   with `--clobber` if it already exists).
4. Rehearse without publishing: run the workflow manually
   (`workflow_dispatch`); it builds and uploads artifacts but skips
   the Release job.

Validate config locally anytime (stdlib only; uses PyYAML if present):

```sh
python packaging/validate_packaging.py
```

## Signing (all optional, secret-driven)

With no secrets, every artifact still builds — unsigned. Users then
get SmartScreen (Windows) / Gatekeeper (macOS) warnings, and the
Android AAB cannot go to Play. Add these repository secrets to sign:

| Platform | Secrets | Effect |
| --- | --- | --- |
| Windows | `WINDOWS_CERTIFICATE_BASE64` (PFX, base64), `WINDOWS_CERTIFICATE_PASSWORD` | PFX imported on the runner, thumbprint injected into the bundle config; NSIS+MSI signed with SHA-256 + timestamp |
| macOS | `APPLE_CERTIFICATE_BASE64` (Developer ID .p12, base64), `APPLE_CERTIFICATE_PASSWORD`, `APPLE_SIGNING_IDENTITY` | App signed with hardened runtime + `macos/entitlements.plist` |
| macOS notarization | `APPLE_ID`, `APPLE_APP_PASSWORD`, `APPLE_TEAM_ID` (plus the signing secrets above) | Tauri submits to Apple notarization and staples the ticket |
| macOS keychain | `KEYCHAIN_PASSWORD` (optional) | Password for the throwaway CI keychain; a default is used when unset |
| Android | `ANDROID_KEYSTORE_BASE64`, `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, `ANDROID_KEY_PASSWORD` | Release APK/AAB signed with the upload key; without them outputs are `app-release-unsigned.apk` + unsigned `.aab` |

Android signing is wired in `apps/android/app/build.gradle` purely
through `TORRA_ANDROID_*` environment variables; the workflow decodes
the keystore secret to a temp file and sets them. Never commit a
keystore, PFX, or .p12.

## Runner / platform limits (honest list)

- **No cross-building.** Each installer is built on its own OS runner;
  PyInstaller sidecars likewise. That is why the workflow is a matrix.
- **macOS is Apple Silicon only.** `macos-14` runners are arm64 and
  GitHub no longer offers a reliable Intel runner. Intel Macs get no
  build until a universal2 sidecar + universal Tauri target are set
  up. `minimumSystemVersion` is 11.0 (first Apple Silicon macOS).
- **Linux is x86_64, built on Ubuntu 22.04** so the `.deb`/AppImage
  link against an older glibc/WebKitGTK and run on newer distros.
  No arm64 Linux, no `.rpm` in the release matrix (config can be
  added to `bundle.linux` later).
- **Windows is x64, per-user NSIS install** (`installMode:
  currentUser`, no admin prompt) plus an MSI. WebView2 is fetched by
  the download bootstrapper at install time, so first install needs
  network on machines without WebView2 (Windows 11 ships it).
- **Signing paths are untested without real certificates.** The
  Windows PFX import and macOS keychain steps follow the standard
  Tauri CI recipe, but no certificate has been run through them yet.
  EV certificates on hardware tokens and Azure Trusted Signing are
  not supported by the PFX path.
- **The sidecar does not include libtorrent or mpv.** Catalog, UI,
  and API work from the bundle alone; actual torrent playback still
  needs those installed on the user's machine (see root README).
  The desktop shell also does not spawn the sidecar yet — bundling
  it is packaging groundwork; wiring the spawn is app work.
- **Icons are placeholders** (see `apps/desktop/README.md`); replace
  before a public release. There is still no `package-lock.json` /
  `Cargo.lock`, so CI uses `npm install`, not `npm ci`.
- **Android**: Gradle wrapper jar is not committed, so CI installs
  Gradle 8.9 via `gradle/actions/setup-gradle` (same as `ci.yml`).
  `versionCode` is not auto-incremented from the tag.
