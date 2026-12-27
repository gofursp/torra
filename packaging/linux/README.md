# Linux packaging (.deb + AppImage)

Config: `bundle.linux` in `apps/desktop/src-tauri/tauri.conf.json`,
mirrored in `tauri.bundle.json` next to this file.

- **.deb**: section `video`, runtime depends on the WebKitGTK stack
  the shell links against: `libwebkit2gtk-4.1-0`, `libgtk-3-0`,
  `libayatana-appindicator3-1`, `librsvg2-2`. Tauri generates the
  `.desktop` entry and icon installation. `mpv` and
  `python3-libtorrent` are intentionally **not** hard depends: the
  app runs without them (playback degrades), and distro package
  names/availability vary. Document them as optional installs instead
  (root README). If a future release wants them as Recommends, add a
  `recommends` list to `bundle.linux.deb` and to the mirror.
- **AppImage**: `bundleMediaFramework: false` — no GStreamer bundle;
  the webview uses the host's media stack. Built on Ubuntu 22.04 in
  CI for older glibc compatibility. AppImage users need FUSE
  (`libfuse2` on Ubuntu 22.04+) to run it.
- **Not built**: `.rpm` (add `bundle.linux.rpm` + `rpm` to the
  workflow bundle list if Fedora/openSUSE demand shows up), arm64,
  Flatpak/Snap.

Build prerequisites (Debian/Ubuntu) are listed in
`apps/desktop/README.md`; CI installs the same set plus `patchelf`
(AppImage tooling).

Local build (after building the sidecar):

```sh
python3 packaging/sidecar/build-sidecar.py
cd apps/desktop
npm install
npm run tauri build -- --bundles deb,appimage \
  --config '{"bundle":{"externalBin":["binaries/torra-server"]}}'
```

Outputs: `apps/desktop/src-tauri/target/release/bundle/deb/*.deb`
and `.../bundle/appimage/*.AppImage`.
