#!/usr/bin/env python3
"""Validate packaging + release configuration syntax and consistency.

Checks (stdlib only; PyYAML used when available):
  1. tauri.conf.json parses; bundle icons/entitlements/hooks exist.
  2. packaging/{windows,linux,macos}/tauri.bundle.json fragments match
     the corresponding bundle section in tauri.conf.json (no drift).
  3. macOS entitlements.plist parses as a plist dict.
  4. WiX fragment template is well-formed XML.
  5. Sidecar entry/spec/build script and vendor fetch script compile
     as Python; packaging/vendor/manifest.json is a valid pinned
     manifest (https URLs, SHA-256 pins, documented unavailability).
  6. .github/workflows/release.yml (and ci.yml) parse as YAML. Without
     PyYAML a minimal structural check runs instead and says so.
  7. Android release signing stays env-driven (no hardcoded keystore).
  8. If RELEASE_TAG=vX.Y.Z is set, it must equal the version in
     tauri.conf.json.
  9. A forbidden competitor name appears in none of the packaging,
     workflow, or edited config files.

Exit code 0 = all checks passed. Run by the release workflow's
validate job and safe to run locally: python packaging/validate_packaging.py
"""
from __future__ import annotations

import json
import os
import plistlib
import py_compile
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC_TAURI = REPO / "apps" / "desktop" / "src-tauri"

# Assembled at runtime so this file itself stays clean under check 9.
FORBIDDEN = bytes([83, 116, 114, 101, 109, 105, 111]).decode()

failures: list[str] = []
notes: list[str] = []


def check(ok: bool, label: str) -> None:
    print(f"{'ok  ' if ok else 'FAIL'}  {label}")
    if not ok:
        failures.append(label)


def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - report any parse failure
        check(False, f"{path.relative_to(REPO)}: invalid JSON ({exc})")
        return None


def resolve_from_src_tauri(rel: str) -> Path:
    return (SRC_TAURI / rel).resolve()


def main() -> int:
    conf = load_json(SRC_TAURI / "tauri.conf.json")
    if conf is None:
        return 1
    bundle = conf.get("bundle", {})
    check(bundle.get("active") is True, "tauri.conf bundle.active is true")

    for icon in bundle.get("icon", []):
        check(resolve_from_src_tauri(icon).is_file(),
              f"bundle icon exists: {icon}")

    fragments = {
        "windows": ("windows", REPO / "packaging/windows/tauri.bundle.json"),
        "linux": ("linux", REPO / "packaging/linux/tauri.bundle.json"),
        "macos": ("macOS", REPO / "packaging/macos/tauri.bundle.json"),
    }
    for name, (key, path) in fragments.items():
        frag = load_json(path)
        if frag is None:
            continue
        check(frag.get("bundle", {}).get(key) == bundle.get(key),
              f"packaging/{name}/tauri.bundle.json matches "
              f"tauri.conf bundle.{key}")

    entitlements = bundle.get("macOS", {}).get("entitlements")
    if entitlements:
        path = resolve_from_src_tauri(entitlements)
        check(path.is_file(), f"entitlements file exists: {entitlements}")
        if path.is_file():
            try:
                parsed = plistlib.loads(path.read_bytes())
                check(isinstance(parsed, dict) and bool(parsed),
                      "entitlements.plist parses as non-empty dict")
            except Exception as exc:  # noqa: BLE001
                check(False, f"entitlements.plist invalid ({exc})")

    hooks = (bundle.get("windows", {}).get("nsis", {})
             .get("installerHooks"))
    if hooks:
        check(resolve_from_src_tauri(hooks).is_file(),
              f"NSIS hooks file exists: {hooks}")

    wix = REPO / "packaging/windows/wix-fragment.wxs"
    try:
        ET.parse(wix)
        check(True, "packaging/windows/wix-fragment.wxs is well-formed XML")
    except Exception as exc:  # noqa: BLE001
        check(False, f"wix-fragment.wxs invalid XML ({exc})")

    for rel in ("packaging/sidecar/torra_server.py",
                "packaging/sidecar/torra-server.spec",
                "packaging/sidecar/build-sidecar.py",
                "packaging/sidecar/vendor_runtime_hook.py",
                "packaging/vendor/fetch-vendor.py",
                "packaging/validate_packaging.py"):
        try:
            py_compile.compile(str(REPO / rel), doraise=True)
            check(True, f"{rel} compiles")
        except Exception as exc:  # noqa: BLE001
            check(False, f"{rel} does not compile ({exc})")

    for rel in (".github/workflows/release.yml",
                ".github/workflows/ci.yml"):
        path = REPO / rel
        if not path.is_file():
            check(False, f"{rel} missing")
            continue
        text = path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            # Minimal fallback: no tabs, has jobs:, balanced braces in
            # ${{ }} expressions. Weaker than a real parse; say so.
            ok = ("\t" not in text and "\njobs:" in text
                  and text.count("${{") == text.count("}}"))
            notes.append(f"{rel}: PyYAML unavailable, structural "
                         "fallback check only")
            check(ok, f"{rel} structural YAML check (no PyYAML)")
        else:
            try:
                doc = yaml.safe_load(text)
                check(isinstance(doc, dict) and "jobs" in doc,
                      f"{rel} parses as YAML with jobs")
            except Exception as exc:  # noqa: BLE001
                check(False, f"{rel} invalid YAML ({exc})")

    gradle = (REPO / "apps/android/app/build.gradle").read_text(
        encoding="utf-8")
    check("TORRA_ANDROID_KEYSTORE" in gradle
          and "signingConfigs" in gradle,
          "android signing config is env-driven")
    check(".keystore" not in gradle and ".jks" not in gradle,
          "android build.gradle hardcodes no keystore path")

    tag = os.environ.get("RELEASE_TAG", "")
    if tag.startswith("v"):
        check(tag[1:] == conf.get("version"),
              f"RELEASE_TAG {tag} matches tauri.conf version "
              f"{conf.get('version')}")

    # Vendor manifest: reuse fetch-vendor.py's own validation so the
    # two can never disagree about what a valid pin looks like.
    vendor_manifest = REPO / "packaging/vendor/manifest.json"
    check(vendor_manifest.is_file(), "packaging/vendor/manifest.json exists")
    if vendor_manifest.is_file():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "fetch_vendor", REPO / "packaging/vendor/fetch-vendor.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.load_manifest(vendor_manifest)
            check(True, "vendor manifest pins are valid "
                        "(https + sha256 / documented unavailable)")
        except Exception as exc:  # noqa: BLE001
            check(False, f"vendor manifest invalid ({exc})")
    # Sidecar windowed build: console=False must stay in the spec,
    # and build-sidecar.py must not pass makespec-only flags --
    # PyInstaller rejects those when a .spec file is given, which
    # broke the v0.2.0 release build on 2026-12-29.
    spec_text = (REPO / "packaging/sidecar/torra-server.spec").read_text(
        encoding="utf-8")
    check("console=False" in spec_text,
          "torra-server.spec keeps console=False (no console window)")
    build_sidecar_text = (
        REPO / "packaging/sidecar/build-sidecar.py").read_text(
            encoding="utf-8")
    makespec_flags = [flag for flag in
                      ("--windowed", "--noconsole", "--nowindowed",
                       "--console")
                      if f'"{flag}"' in build_sidecar_text
                      or f"'{flag}'" in build_sidecar_text]
    check(not makespec_flags,
          "build-sidecar.py passes no makespec-only flags with .spec"
          + (f" (found {makespec_flags})" if makespec_flags else ""))

    release_text = (REPO / ".github/workflows/release.yml").read_text(
        encoding="utf-8")
    check("fetch-vendor.py" in release_text
          and release_text.index("fetch-vendor.py")
          < release_text.index("build-sidecar.py"),
          "release.yml fetches vendor artifacts before sidecar build")

    scanned = [
        p for p in (REPO / "packaging").rglob("*")
        # Downloaded vendor binaries/caches are not source files.
        if "vendor/dist" not in p.as_posix()
        and "vendor/.cache" not in p.as_posix()
    ] + [
        REPO / ".github/workflows/release.yml",
        SRC_TAURI / "tauri.conf.json",
        REPO / "apps/android/app/build.gradle",
    ]
    offenders = []
    for path in scanned:
        if path.is_file() and path.suffix not in {".pyc"}:
            try:
                if FORBIDDEN.lower() in path.read_text(
                        encoding="utf-8", errors="ignore").lower():
                    offenders.append(str(path.relative_to(REPO)))
            except OSError:
                pass
    check(not offenders,
          "forbidden competitor name absent from packaging/release files"
          + (f" (found in {offenders})" if offenders else ""))

    for note in notes:
        print(f"note  {note}")
    if failures:
        print(f"\n{len(failures)} check(s) failed")
        return 1
    print("\nall packaging checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
