#!/usr/bin/env python3
"""Build the torra-server sidecar and place it for Tauri externalBin.

Usage:
    python packaging/sidecar/build-sidecar.py [--triple TRIPLE]
                                              [--skip-smoke-test]
                                              [--no-vendor]
                                              [--vendor-dir DIR]

Vendor bundling: if packaging/vendor/dist/<platform>/ exists (see
packaging/vendor/fetch-vendor.py), the pinned libtorrent module and
mpv binary are frozen into the sidecar. Without it the build is the
plain stdlib-only sidecar, exactly as before. --no-vendor forces the
plain build even when a vendor dist is present.

Requires PyInstaller in the current interpreter
(``pip install "pyinstaller>=6,<7"``). PyInstaller cannot
cross-compile: the binary is for the OS/architecture running this
script, and the target triple is derived from that unless overridden
(override only if you know the produced binary really matches it,
e.g. a universal2 macOS build).

Output:
    apps/desktop/src-tauri/binaries/torra-server-<triple>[.exe]

which is the name Tauri resolves ``"externalBin": ["binaries/torra-server"]``
to at bundle time. The release workflow injects that externalBin via
``tauri build --config`` so plain local/CI builds without a sidecar
keep working.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC = REPO_ROOT / "packaging" / "sidecar" / "torra-server.spec"
BINARIES_DIR = REPO_ROOT / "apps" / "desktop" / "src-tauri" / "binaries"
WORK_DIR = REPO_ROOT / "packaging" / "sidecar" / "build"
DIST_DIR = REPO_ROOT / "packaging" / "sidecar" / "dist"
VENDOR_DIST_ROOT = REPO_ROOT / "packaging" / "vendor" / "dist"


def vendor_label() -> str | None:
    system = platform.system()
    arm = platform.machine().lower() in {"arm64", "aarch64"}
    if system == "Windows" and not arm:
        return "windows-x64"
    if system == "Linux" and not arm:
        return "linux-x64"
    if system == "Darwin" and arm:
        return "macos-arm64"
    return None


def describe_vendor(vendor_dir: Path) -> str:
    stamp = vendor_dir / ".vendor-stamp.json"
    try:
        artifacts = json.loads(
            stamp.read_text(encoding="utf-8"))["artifacts"]
    except (OSError, ValueError, KeyError):
        return f"vendor dist {vendor_dir} (no readable stamp)"
    parts = []
    for key, art in sorted(artifacts.items()):
        if art.get("status") == "unavailable":
            parts.append(f"{key}: unavailable (system copy used)")
        else:
            parts.append(f"{key} {art.get('version', '?')}")
    return f"vendor dist {vendor_dir}: " + ", ".join(parts)


def detect_triple() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    arm = machine in {"arm64", "aarch64"}
    if system == "Windows":
        return "aarch64-pc-windows-msvc" if arm else "x86_64-pc-windows-msvc"
    if system == "Darwin":
        return "aarch64-apple-darwin" if arm else "x86_64-apple-darwin"
    if system == "Linux":
        return "aarch64-unknown-linux-gnu" if arm else "x86_64-unknown-linux-gnu"
    raise SystemExit(f"build-sidecar: unsupported platform {system!r}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--triple", default=None,
                    help="target triple for the output filename "
                         "(default: detect from this machine)")
    ap.add_argument("--skip-smoke-test", action="store_true",
                    help="do not run the built binary with --help")
    ap.add_argument("--no-vendor", action="store_true",
                    help="build without bundled libtorrent/mpv even "
                         "if packaging/vendor/dist exists")
    ap.add_argument("--vendor-dir", type=Path, default=None,
                    help="vendor dist directory to bundle from "
                         "(default: packaging/vendor/dist/<platform>)")
    args = ap.parse_args()

    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print('build-sidecar: PyInstaller not installed; run '
              'pip install "pyinstaller>=6,<7"', file=sys.stderr)
        return 2

    triple = args.triple or detect_triple()
    exe_suffix = ".exe" if "windows" in triple else ""

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        # No makespec-only flags here: PyInstaller rejects them when
        # a .spec file is given ("makespec options not valid when a
        # .spec file is given"), which broke the v0.2.0 release
        # build on 2026-12-29. The windowed/no-console behaviour
        # lives in torra-server.spec (console=False) and is guarded
        # by packaging/validate_packaging.py.
        "--workpath", str(WORK_DIR),
        "--distpath", str(DIST_DIR),
        str(SPEC),
    ]
    env = dict(os.environ)
    if args.no_vendor:
        env["TORRA_NO_VENDOR"] = "1"
        env.pop("TORRA_VENDOR_DIR", None)
        print("build-sidecar: vendor bundling disabled (--no-vendor)")
    else:
        label = vendor_label()
        vendor_dir = args.vendor_dir or (
            VENDOR_DIST_ROOT / label if label else None)
        if vendor_dir is not None and vendor_dir.is_dir():
            env["TORRA_VENDOR_DIR"] = str(vendor_dir)
            env.pop("TORRA_NO_VENDOR", None)
            print(f"build-sidecar: bundling {describe_vendor(vendor_dir)}")
        else:
            env.pop("TORRA_VENDOR_DIR", None)
            print("build-sidecar: no vendor dist found; building "
                  "without bundled libtorrent/mpv (run "
                  "packaging/vendor/fetch-vendor.py first to bundle "
                  "them)")
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=REPO_ROOT, env=env)

    built = DIST_DIR / f"torra-server{exe_suffix}"
    if not built.is_file():
        print(f"build-sidecar: expected output missing: {built}",
              file=sys.stderr)
        return 1

    BINARIES_DIR.mkdir(parents=True, exist_ok=True)
    dest = BINARIES_DIR / f"torra-server-{triple}{exe_suffix}"
    shutil.copy2(built, dest)
    print(f"build-sidecar: {dest} ({dest.stat().st_size} bytes)")

    if not args.skip_smoke_test:
        # --help must exit 0 without starting the server.
        result = subprocess.run(
            [str(dest), "--help"], capture_output=True, text=True,
            timeout=60,
        )
        if result.returncode != 0:
            print("build-sidecar: smoke test failed\n"
                  f"stdout: {result.stdout}\nstderr: {result.stderr}",
                  file=sys.stderr)
            return 1
        print("build-sidecar: smoke test ok (torra-server --help)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
