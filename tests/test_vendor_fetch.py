"""Unit tests for packaging/vendor/fetch-vendor.py (no network)."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "fetch_vendor", REPO / "packaging" / "vendor" / "fetch-vendor.py")
fetch_vendor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fetch_vendor)


def make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def manifest_for(archive_bytes: bytes, **overrides) -> dict:
    art = {
        "name": "libtorrent",
        "version": "9.9.9",
        "url": "https://example.invalid/libtorrent-test.whl",
        "sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "size": len(archive_bytes),
        "archive": "wheel",
        "dest": "libtorrent-pkg",
        "module": "libtorrent-pkg/libtorrent",
    }
    art.update(overrides)
    unavailable = {"name": "mpv", "version": None,
                   "status": "unavailable", "reason": "test"}
    return {"schema": 1, "python": "3.12", "platforms": {
        "windows-x64": {"mpv": unavailable, "libtorrent": art},
        "linux-x64": {"mpv": unavailable, "libtorrent": art},
        "macos-arm64": {"mpv": unavailable, "libtorrent": art},
    }}


class ManifestTests(unittest.TestCase):
    def test_real_manifest_is_valid(self):
        manifest = fetch_vendor.load_manifest(
            REPO / "packaging" / "vendor" / "manifest.json")
        self.assertEqual(set(manifest["platforms"]),
                         set(fetch_vendor.PLATFORMS))
        linux_mpv = manifest["platforms"]["linux-x64"]["mpv"]
        self.assertEqual(linux_mpv["status"], "unavailable")
        self.assertTrue(linux_mpv["reason"])

    def test_bad_sha_rejected(self):
        manifest = manifest_for(b"x", sha256="not-a-hash")
        with self.assertRaises(fetch_vendor.VendorError):
            fetch_vendor.validate_manifest(manifest)

    def test_http_url_rejected(self):
        manifest = manifest_for(
            b"x", url="http://example.invalid/x.whl")
        with self.assertRaises(fetch_vendor.VendorError):
            fetch_vendor.validate_manifest(manifest)


class ExtractionSafetyTests(unittest.TestCase):
    def test_zip_traversal_rejected(self):
        data = make_zip({"../evil.txt": b"no"})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fetch_vendor.VendorError):
                fetch_vendor.extract_zip(data, Path(tmp))
            self.assertFalse((Path(tmp).parent / "evil.txt").exists())

    def test_zip_absolute_path_rejected(self):
        data = make_zip({"/tmp/evil.txt": b"no"})
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fetch_vendor.VendorError):
                fetch_vendor.extract_zip(data, Path(tmp))

    def test_tar_symlink_rejected(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("mpv.app/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            archive.addfile(info)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fetch_vendor.VendorError):
                fetch_vendor.extract_tar_gz(buffer.getvalue(), Path(tmp))


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.archive = make_zip({
            "libtorrent/__init__.cpython-312-x86_64-linux-gnu.so": b"ELF",
            "libtorrent/py.typed": b"",
        })
        self.manifest = manifest_for(self.archive)

    def fake_download(self, url, dest):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(self.archive)

    def test_fetch_installs_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist_root = Path(tmp) / "dist"
            cache = Path(tmp) / "cache"
            with mock.patch.object(fetch_vendor, "download_file",
                                   side_effect=self.fake_download) as dl:
                fetch_vendor.fetch_platform(
                    "linux-x64", self.manifest, dist_root, cache)
                self.assertEqual(dl.call_count, 1)
                # Second run: stamp matches, no network.
                fetch_vendor.fetch_platform(
                    "linux-x64", self.manifest, dist_root, cache)
                self.assertEqual(dl.call_count, 1)
            installed = (dist_root / "linux-x64" / "libtorrent-pkg"
                         / "libtorrent")
            self.assertTrue(installed.is_dir())
            stamp = json.loads(
                (dist_root / "linux-x64" / ".vendor-stamp.json")
                .read_text())
            self.assertEqual(
                stamp["artifacts"]["mpv"], {"status": "unavailable"})

    def test_checksum_mismatch_fails_closed(self):
        manifest = manifest_for(self.archive, sha256="0" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            dist_root = Path(tmp) / "dist"
            cache = Path(tmp) / "cache"
            with mock.patch.object(fetch_vendor, "download_file",
                                   side_effect=self.fake_download):
                with self.assertRaises(fetch_vendor.VendorError):
                    fetch_vendor.fetch_platform(
                        "linux-x64", manifest, dist_root, cache)
            # Nothing installed, bad download deleted.
            self.assertFalse(
                (dist_root / "linux-x64" / "libtorrent-pkg").exists())
            self.assertEqual(list(cache.rglob("*.whl")), [])

    def test_require_all_fails_on_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(fetch_vendor.VendorError):
                fetch_vendor.fetch_platform(
                    "linux-x64", self.manifest, Path(tmp) / "dist",
                    Path(tmp) / "cache", require_all=True)


if __name__ == "__main__":
    unittest.main()
