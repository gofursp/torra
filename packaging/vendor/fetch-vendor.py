#!/usr/bin/env python3
"""Fetch pinned libtorrent + mpv vendor artifacts for the sidecar.

Usage:
    python packaging/vendor/fetch-vendor.py [--platform LABEL]
                                            [--all] [--force]
    python packaging/vendor/fetch-vendor.py --check [--platform LABEL]

Reads packaging/vendor/manifest.json (pinned version + official URL +
SHA-256 per platform: windows-x64, linux-x64, macos-arm64), downloads
each artifact into packaging/vendor/.cache/, verifies its SHA-256
(fail-closed: a mismatch deletes the download and exits non-zero,
nothing is extracted), extracts it safely (absolute paths, ``..``
traversal, and link entries are rejected) into
packaging/vendor/dist/<platform>/, and writes a stamp file there.

Idempotent: if dist/<platform>/.vendor-stamp.json already matches the
manifest and the expected files exist, no network access happens.
``--force`` re-downloads and re-extracts. ``--check`` never downloads:
it validates the manifest and reports whether dist/ matches it.

An artifact marked ``"status": "unavailable"`` in the manifest (mpv
on Linux: no official standalone binary exists) is skipped with a
warning; the remaining artifacts still install. ``--require-all``
turns that warning into a failure.

Stdlib only, so release CI can run it right after setup-python.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VENDOR_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST = VENDOR_DIR / "manifest.json"
DEFAULT_DIST_ROOT = VENDOR_DIR / "dist"
DEFAULT_CACHE_DIR = VENDOR_DIR / ".cache"
STAMP_NAME = ".vendor-stamp.json"
PLATFORMS = ("windows-x64", "linux-x64", "macos-arm64")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class VendorError(RuntimeError):
    pass


def detect_platform() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    arm = machine in {"arm64", "aarch64"}
    if system == "Windows" and not arm:
        return "windows-x64"
    if system == "Linux" and not arm:
        return "linux-x64"
    if system == "Darwin" and arm:
        return "macos-arm64"
    raise VendorError(
        f"no pinned vendor artifacts for {system}/{machine}; "
        f"supported: {', '.join(PLATFORMS)} (pass --platform to fetch "
        "another platform's artifacts anyway)")


def load_manifest(path: Path) -> dict:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise VendorError(f"cannot read manifest {path}: {exc}") from exc
    validate_manifest(manifest)
    return manifest


def validate_manifest(manifest: dict) -> None:
    if manifest.get("schema") != 1:
        raise VendorError("manifest schema must be 1")
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or set(platforms) != set(PLATFORMS):
        raise VendorError(
            f"manifest platforms must be exactly {list(PLATFORMS)}")
    for label, artifacts in platforms.items():
        if not isinstance(artifacts, dict) or not artifacts:
            raise VendorError(f"{label}: no artifacts")
        for key, art in artifacts.items():
            where = f"{label}/{key}"
            if art.get("status") == "unavailable":
                if not art.get("reason"):
                    raise VendorError(f"{where}: unavailable needs a reason")
                if art.get("url") or art.get("sha256"):
                    raise VendorError(
                        f"{where}: unavailable must not carry url/sha256")
                continue
            for field in ("name", "version", "url", "sha256", "size",
                          "archive", "dest"):
                if not art.get(field):
                    raise VendorError(f"{where}: missing {field}")
            if not str(art["url"]).startswith("https://"):
                raise VendorError(f"{where}: url must be https")
            if not SHA256_RE.match(str(art["sha256"])):
                raise VendorError(f"{where}: sha256 must be 64 hex chars")
            if art["archive"] not in ("zip", "wheel", "zip+tar.gz"):
                raise VendorError(
                    f"{where}: unknown archive {art['archive']!r}")
            if art["archive"] == "zip+tar.gz" and not art.get("nested"):
                raise VendorError(f"{where}: zip+tar.gz needs nested name")
            dest = str(art["dest"])
            if dest.startswith(("/", "\\")) or ".." in Path(dest).parts:
                raise VendorError(f"{where}: unsafe dest {dest!r}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_file(url: str, dest: Path) -> None:
    """Download url to dest (via a .part file). https only."""
    if not url.startswith("https://"):
        raise VendorError(f"refusing non-https download: {url}")
    part = dest.with_suffix(dest.suffix + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url, headers={"User-Agent": "torra-fetch-vendor/1"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response, \
                part.open("wb") as out:
            shutil.copyfileobj(response, out, length=1 << 20)
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise VendorError(f"download failed for {url}: {exc}") from exc
    part.replace(dest)


def _safe_member_path(base: Path, member_name: str) -> Path:
    """Resolve an archive member inside base, or raise VendorError."""
    if not member_name or member_name.endswith("/"):
        return base  # directory entry
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise VendorError(f"unsafe absolute path in archive: {member_name!r}")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise VendorError(f"path traversal in archive: {member_name!r}")
    target = base.joinpath(*parts)
    if os.path.commonpath([str(base.resolve()), str(target.resolve())]) \
            != str(base.resolve()):
        raise VendorError(f"archive member escapes dest: {member_name!r}")
    return target


def extract_zip(data: bytes | Path, base: Path) -> list[str]:
    extracted = []
    source = io.BytesIO(data) if isinstance(data, bytes) else data
    with zipfile.ZipFile(source) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            # Reject symlink entries (unix mode symlink bit).
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise VendorError(
                    f"symlink entry in archive: {info.filename!r}")
            target = _safe_member_path(base, info.filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out, length=1 << 20)
            extracted.append(str(target.relative_to(base)))
    return extracted


def extract_tar_gz(data: bytes, base: Path) -> list[str]:
    extracted = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise VendorError(
                    f"non-regular entry in archive: {member.name!r} "
                    f"(type {member.type!r}); links/devices are refused")
            target = _safe_member_path(base, member.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            src = archive.extractfile(member)
            if src is None:
                raise VendorError(f"cannot read {member.name!r} from tar")
            with src, target.open("wb") as out:
                shutil.copyfileobj(src, out, length=1 << 20)
            if member.mode & 0o111:
                target.chmod(target.stat().st_mode | 0o755)
            extracted.append(str(target.relative_to(base)))
    return extracted


def extract_artifact(art: dict, archive_path: Path, dest_dir: Path) -> None:
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True)
    kind = art["archive"]
    if kind in ("zip", "wheel"):
        extract_zip(archive_path, dest_dir)
    elif kind == "zip+tar.gz":
        with zipfile.ZipFile(archive_path) as archive:
            names = archive.namelist()
            if art["nested"] not in names:
                raise VendorError(
                    f"{art['name']}: nested {art['nested']!r} not in "
                    f"archive (has {names})")
            nested_data = archive.read(art["nested"])
        extract_tar_gz(nested_data, dest_dir)
    else:  # validated earlier; unreachable
        raise VendorError(f"unknown archive kind {kind!r}")


def expected_paths(art: dict) -> list[str]:
    paths = [art["dest"]]
    for field in ("binary", "module"):
        if art.get(field):
            paths.append(art[field])
    return paths


def stamp_for(label: str, artifacts: dict) -> dict:
    return {
        "platform": label,
        "artifacts": {
            key: ({"status": "unavailable"}
                  if art.get("status") == "unavailable" else
                  {"name": art["name"], "version": art["version"],
                   "sha256": art["sha256"], "dest": art["dest"]})
            for key, art in artifacts.items()
        },
    }


def dist_matches(dist_dir: Path, label: str, artifacts: dict) -> bool:
    stamp_path = dist_dir / STAMP_NAME
    if not stamp_path.is_file():
        return False
    try:
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if stamp != stamp_for(label, artifacts):
        return False
    for art in artifacts.values():
        if art.get("status") == "unavailable":
            continue
        for rel in expected_paths(art):
            if not (dist_dir / rel).exists():
                return False
    return True


def fetch_platform(label: str, manifest: dict, dist_root: Path,
                   cache_dir: Path, force: bool = False,
                   require_all: bool = False) -> Path:
    artifacts = manifest["platforms"][label]
    dist_dir = dist_root / label
    unavailable = [k for k, a in artifacts.items()
                   if a.get("status") == "unavailable"]
    for key in unavailable:
        print(f"fetch-vendor: WARNING {label}/{key} unavailable: "
              f"{artifacts[key]['reason']}", file=sys.stderr)
    if unavailable and require_all:
        raise VendorError(
            f"{label}: {', '.join(unavailable)} unavailable and "
            "--require-all was given")
    if not force and dist_matches(dist_dir, label, artifacts):
        print(f"fetch-vendor: {label} already up to date in {dist_dir}")
        return dist_dir

    dist_dir.mkdir(parents=True, exist_ok=True)
    for key, art in artifacts.items():
        if art.get("status") == "unavailable":
            continue
        filename = art["url"].rsplit("/", 1)[-1]
        cached = cache_dir / label / filename
        if force or not cached.is_file() \
                or sha256_file(cached) != art["sha256"]:
            print(f"fetch-vendor: downloading {art['name']} "
                  f"{art['version']} for {label} from {art['url']}")
            download_file(art["url"], cached)
        actual = sha256_file(cached)
        if actual != art["sha256"]:
            cached.unlink(missing_ok=True)
            raise VendorError(
                f"{label}/{key}: SHA-256 mismatch (fail-closed, "
                f"download deleted)\n  expected {art['sha256']}\n"
                f"  actual   {actual}\n  url      {art['url']}")
        actual_size = cached.stat().st_size
        if actual_size != art["size"]:
            cached.unlink(missing_ok=True)
            raise VendorError(
                f"{label}/{key}: size mismatch (fail-closed, "
                f"download deleted)\n  expected {art['size']} bytes\n"
                f"  actual   {actual_size} bytes")
        print(f"fetch-vendor: {art['name']} {art['version']} "
              f"sha256 verified ({actual[:16]}...)")
        # Extract into a temp sibling, then swap in, so a failed
        # extraction never leaves a half-installed artifact behind.
        dest_dir = dist_dir / art["dest"]
        with tempfile.TemporaryDirectory(
                dir=dist_dir, prefix=f".{art['dest']}-") as tmp:
            staged = Path(tmp) / art["dest"]
            extract_artifact(art, cached, staged)
            for rel in expected_paths(art):
                staged_rel = Path(tmp) / rel
                if not staged_rel.exists():
                    raise VendorError(
                        f"{label}/{key}: expected {rel} after "
                        "extraction, not found; archive layout changed?")
            if dest_dir.exists():
                shutil.rmtree(dest_dir)
            staged.replace(dest_dir)
        binary = art.get("binary")
        if binary:
            path = dist_dir / binary
            if os.name != "nt":
                path.chmod(path.stat().st_mode | 0o755)
        print(f"fetch-vendor: installed {label}/{key} -> {dest_dir}")

    stamp_path = dist_dir / STAMP_NAME
    stamp_path.write_text(
        json.dumps(stamp_for(label, artifacts), indent=2) + "\n",
        encoding="utf-8")
    return dist_dir


def check_platform(label: str, manifest: dict, dist_root: Path) -> bool:
    artifacts = manifest["platforms"][label]
    for key, art in artifacts.items():
        if art.get("status") == "unavailable":
            print(f"check {label}/{key}: unavailable (documented in "
                  "manifest)")
        else:
            print(f"check {label}/{key}: {art['name']} {art['version']} "
                  f"sha256={art['sha256'][:16]}... {art['url']}")
    dist_dir = dist_root / label
    if dist_matches(dist_dir, label, artifacts):
        print(f"check {label}: dist present and matches manifest "
              f"({dist_dir})")
        return True
    print(f"check {label}: dist missing or stale ({dist_dir}); "
          "run without --check to fetch")
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--platform", choices=PLATFORMS, default=None,
                    help="platform label (default: detect this machine)")
    ap.add_argument("--all", action="store_true",
                    help="fetch/check every platform in the manifest")
    ap.add_argument("--check", action="store_true",
                    help="validate manifest + dist only; no downloads. "
                         "Exit 1 if a checked platform's dist is "
                         "missing/stale (manifest-only problems also "
                         "exit 1).")
    ap.add_argument("--force", action="store_true",
                    help="re-download and re-extract even if up to date")
    ap.add_argument("--require-all", action="store_true",
                    help="fail if any artifact is marked unavailable")
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    ap.add_argument("--dist-root", type=Path, default=DEFAULT_DIST_ROOT)
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    args = ap.parse_args(argv)

    try:
        manifest = load_manifest(args.manifest)
        labels = list(PLATFORMS) if args.all else [
            args.platform or detect_platform()]
        if args.check:
            ok = all(check_platform(label, manifest, args.dist_root)
                     for label in labels)
            return 0 if ok else 1
        for label in labels:
            fetch_platform(label, manifest, args.dist_root,
                           args.cache_dir, force=args.force,
                           require_all=args.require_all)
    except VendorError as exc:
        print(f"fetch-vendor: ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
