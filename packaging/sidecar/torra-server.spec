# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the torra-server sidecar (one file, console).

Build via packaging/sidecar/build-sidecar.py, which places the result
at apps/desktop/src-tauri/binaries/torra-server-<target-triple>[.exe]
where Tauri's externalBin expects it. PyInstaller cannot cross-build:
run this on the OS/architecture the binary is for (the release
workflow's matrix does exactly that).

Notes:
- onefile + console: the server logs to stdout; the shell can capture
  it. Startup pays a one-time self-extraction cost (~100 ms scale).
- upx=False: UPX-packed binaries break macOS notarization and trip
  Windows AV heuristics; size is not worth it.
- libtorrent/mpv are deliberately excluded (native, platform-specific,
  not reliably pip-installable). Playback needs them installed on the
  user's machine; catalog/UI/API work without them.
"""
import os

SPEC_DIR = os.path.dirname(os.path.abspath(SPEC))
REPO_ROOT = os.path.abspath(os.path.join(SPEC_DIR, "..", ".."))

a = Analysis(
    [os.path.join(SPEC_DIR, "torra_server.py")],
    pathex=[REPO_ROOT],
    binaries=[],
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
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "test",
        "unittest",
        "pydoc",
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
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    # macOS: leave unset so the release workflow's codesign/notarize
    # step (APPLE_SIGNING_IDENTITY) owns signing; ad-hoc signing here
    # would fight it. Entitlements come from the app bundle.
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
