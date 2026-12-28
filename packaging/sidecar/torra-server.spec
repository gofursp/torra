# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the torra-server sidecar (one file, windowed).

Build via packaging/sidecar/build-sidecar.py, which places the result
at apps/desktop/src-tauri/binaries/torra-server-<target-triple>[.exe]
where Tauri's externalBin expects it. PyInstaller cannot cross-build:
run this on the OS/architecture the binary is for (the release
workflow's matrix does exactly that).

Notes:
- onefile + windowed (console=False): on Windows the sidecar must
  never show a console window; the desktop shell shows its loading
  page instead and captures output via the log file / null stdio.
  Startup pays a one-time self-extraction cost (~100 ms scale).
- upx=False: UPX-packed binaries break macOS notarization and trip
  Windows AV heuristics; size is not worth it.
- Vendor bundling (phase 4): if packaging/vendor/dist/<platform>/
  exists (created by packaging/vendor/fetch-vendor.py from the pinned
  manifest), the libtorrent Python module and the mpv binary tree are
  frozen in under vendor/ (vendor/libtorrent-pkg/, vendor/mpv/),
  exactly where torrent_player.playback's runtime discovery looks
  first (TORRA_MPV_PATH / TORRA_LIBTORRENT_PATH, then the bundle
  dir); a runtime hook also puts bundled mpv on PATH. Without a vendor dist the
  build is exactly the old one (libtorrent excluded, system mpv /
  libtorrent used at runtime). TORRA_VENDOR_DIR overrides the dist
  location; build-sidecar.py sets it (or TORRA_NO_VENDOR=1 to force
  the no-vendor build).
- Linux bundles libtorrent only: no official standalone mpv artifact
  exists to pin (see packaging/vendor/manifest.json), so Linux still
  uses the system mpv.
"""
import os
import platform
import sys

SPEC_DIR = os.path.dirname(os.path.abspath(SPEC))
REPO_ROOT = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))


def _vendor_label():
    machine = platform.machine().lower()
    arm = machine in {"arm64", "aarch64"}
    if sys.platform.startswith("win") and not arm:
        return "windows-x64"
    if sys.platform.startswith("linux") and not arm:
        return "linux-x64"
    if sys.platform == "darwin" and arm:
        return "macos-arm64"
    return None


def _collect_vendor():
    """Return (binaries, pathex_extra, hiddenimports_extra, has_mpv).

    binaries entries are (source_path, dest_dir_in_bundle). The
    libtorrent wheel layout is preserved (package dir plus the
    sibling libtorrent.dylibs/ on macOS) so the extension's
    @loader_path-relative library references keep resolving.
    """
    if os.environ.get("TORRA_NO_VENDOR") == "1":
        print("torra-server.spec: TORRA_NO_VENDOR=1, vendor disabled")
        return [], [], [], False
    vendor_dir = os.environ.get("TORRA_VENDOR_DIR")
    if not vendor_dir:
        label = _vendor_label()
        if label:
            vendor_dir = os.path.join(
                REPO_ROOT, "packaging", "vendor", "dist", label)
    if not vendor_dir or not os.path.isdir(vendor_dir):
        print("torra-server.spec: no vendor dist "
              f"({vendor_dir or 'unsupported platform'}); building "
              "without bundled libtorrent/mpv. Run "
              "packaging/vendor/fetch-vendor.py to bundle them.")
        return [], [], [], False

    binaries = []
    pathex_extra = []
    hiddenimports_extra = []
    has_mpv = False

    pkg_dir = os.path.join(vendor_dir, "libtorrent-pkg")
    if os.path.isdir(os.path.join(pkg_dir, "libtorrent")):
        # Frozen as plain binaries under vendor/libtorrent-pkg/,
        # NOT via pathex/hiddenimports: playback.load_libtorrent()
        # discovers and imports the bundled copy from there, and
        # keeping "libtorrent" in excludes stops PyInstaller from
        # also freezing a system-installed copy at the bundle root.
        hiddenimports_extra.append("libtorrent")
        for root, _dirs, files in os.walk(pkg_dir):
            for name in files:
                if name.endswith((".so", ".pyd", ".dylib", ".dll")):
                    src = os.path.join(root, name)
                    dest = os.path.join(
                        "vendor", "libtorrent-pkg",
                        os.path.relpath(root, pkg_dir))
                    binaries.append((src, dest))
        print(f"torra-server.spec: bundling libtorrent from {pkg_dir}")

    mpv_dir = os.path.join(vendor_dir, "mpv")
    if os.path.isdir(mpv_dir):
        for root, _dirs, files in os.walk(mpv_dir):
            for name in files:
                src = os.path.join(root, name)
                dest = os.path.join(
                    "vendor", "mpv", os.path.relpath(root, mpv_dir))
                binaries.append((src, dest))
        has_mpv = bool(binaries)
        print(f"torra-server.spec: bundling mpv from {mpv_dir}")

    return binaries, pathex_extra, hiddenimports_extra, has_mpv


_vendor_binaries, _vendor_pathex, _vendor_hidden, _has_mpv = \
    _collect_vendor()

a = Analysis(
    [os.path.join(SPEC_DIR, "torra_server.py")],
    pathex=[REPO_ROOT] + _vendor_pathex,
    binaries=_vendor_binaries,
    datas=[],
    hiddenimports=[
        "torrent_player",
        "torrent_player.addons",
        "torrent_player.api",
        "torrent_player.catalog",
        "torrent_player.cli",
        "torrent_player.playback",
        "torrent_player.range_bridge",
        "torrent_player.scheduler",
        "torrent_player.state",
        "torrent_player.store",
        "torrent_player.subtitles",
        "torrent_player.webui",
        "torrent_player.adapters",
        "torrent_player.adapters.libtorrent_adapter",
        "torrent_player.adapters.mpv_adapter",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=(
        [os.path.join(SPEC_DIR, "vendor_runtime_hook.py")]
        if _has_mpv else []
    ),
    excludes=[
        "tkinter",
        "test",
        "unittest",
        "pydoc",
        # Always excluded as a PyInstaller-collected module: the
        # bundled copy ships as vendor binaries (see above) and is
        # loaded by playback.load_libtorrent() at runtime.
        "libtorrent",
    ],
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="torra-server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    # macOS: leave unset so the release workflow's codesign/notarize
    # step (APPLE_SIGNING_IDENTITY) owns signing; ad-hoc signing here
    # would fight it. Entitlements come from the app bundle.
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
