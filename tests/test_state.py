import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from torrent_player.addons import AddonServer, Manifest
from torrent_player.catalog import ContinueWatching, Library
from torrent_player.example_addon import build_router
from torrent_player.state import DEFAULT_SETTINGS, TorraState

PASSWORD = "correct horse battery staple"

# Same backoff shape as the production retry helpers: 11 attempts
# over ~11.5 s.
_CLEANUP_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.5, 2.0,
                         2.5, 3.0)


def _cleanup_temp_dir(tmp):
    """``TemporaryDirectory.cleanup()`` with retry, not error-swallowing.

    On Windows a scanner/indexer briefly holding a just-written
    state file makes cleanup raise ``PermissionError`` (WinError
    5/32) even though the tree deletes fine a moment later.
    Retrying keeps that transient lock from failing an otherwise
    passing test; a lock that outlasts the window still raises, so
    a genuinely undeletable tree is never silently ignored (no
    ``ignore_cleanup_errors``).  ``cleanup()`` is safe to re-call:
    it re-runs the rmtree while the directory still exists.
    """
    for delay in (*_CLEANUP_RETRY_DELAYS, None):
        try:
            tmp.cleanup()
            return
        except OSError:
            if delay is None:
                raise
            time.sleep(delay)


class FakeAddonClient:
    """Stand-in for AddonClient: manifest() without any network."""

    def __init__(self, url, manifest, with_urls=True):
        self.requested_url = url
        self._manifest = manifest
        if with_urls:
            base = url.removesuffix("/manifest.json").rstrip("/")
            self.base_url = base
            self.manifest_url = base + "/manifest.json"

    def manifest(self):
        return self._manifest


def fake_factory(manifest, calls=None, with_urls=True):
    def factory(url):
        if calls is not None:
            calls.append(url)
        return FakeAddonClient(url, manifest, with_urls=with_urls)
    return factory


def make_manifest(version="1.0.0", name="Example Addon",
                  addon_id="org.example.addon"):
    return Manifest(id=addon_id, version=version, name=name,
                    resources=["stream"], types=["movie"])


class TempStateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(_cleanup_temp_dir, self._tmp)
        self.path = Path(self._tmp.name) / "nested" / "state.json"

    def read_doc(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class TestTempCleanupRetry(unittest.TestCase):
    def test_cleanup_retries_transient_windows_lock(self):
        tmp = mock.Mock()
        tmp.cleanup.side_effect = [
            PermissionError(32, "file in use"),
            PermissionError(32, "file in use"),
            None,
        ]
        with mock.patch("time.sleep") as sleep:
            _cleanup_temp_dir(tmp)  # must not raise
        self.assertEqual(tmp.cleanup.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_cleanup_final_failure_still_raises(self):
        # Retry is not ignore-errors: a tree that never unlocks
        # still fails loudly after the full window.
        tmp = mock.Mock()
        tmp.cleanup.side_effect = PermissionError(32, "file in use")
        with mock.patch("time.sleep") as sleep:
            with self.assertRaises(PermissionError):
                _cleanup_temp_dir(tmp)
        self.assertEqual(tmp.cleanup.call_count,
                         len(_CLEANUP_RETRY_DELAYS) + 1)
        self.assertEqual(sleep.call_count, len(_CLEANUP_RETRY_DELAYS))


class TestSettings(TempStateTestCase):
    def test_defaults_and_copy_isolation(self):
        state = TorraState(self.path)
        self.assertEqual(state.settings, DEFAULT_SETTINGS)
        leaked = state.settings
        leaked["theme"] = "light"
        leaked["subtitle_langs"].append("fra")
        self.assertEqual(state.settings, DEFAULT_SETTINGS)

    def test_partial_update_returns_full_validated_settings(self):
        state = TorraState(self.path)
        result = state.update_settings({
            "subtitle_langs": [" IND ", "eng", "ind"],  # normalized+deduped
            "buffer_seconds": 90,
            "hwdec": False,
            "player": " vlc ",
            "theme": "light",
        })
        self.assertEqual(result, {
            "subtitle_langs": ["ind", "eng"],
            "buffer_seconds": 90,
            "hwdec": False,
            "player": "vlc",
            "theme": "light",
            "tmdb_api_key": "",
        })
        # Partial: untouched keys keep their values.
        result = state.update_settings({"theme": "dark"})
        self.assertEqual(result["buffer_seconds"], 90)
        self.assertEqual(result["theme"], "dark")

    def test_buffer_bounds(self):
        state = TorraState()
        self.assertEqual(
            state.update_settings({"buffer_seconds": 10})["buffer_seconds"],
            10)
        self.assertEqual(
            state.update_settings({"buffer_seconds": 300})["buffer_seconds"],
            300)
        for bad in (9, 301, 0, -60):
            with self.assertRaises(ValueError, msg=repr(bad)):
                state.update_settings({"buffer_seconds": bad})

    def test_invalid_settings_rejected_and_unchanged(self):
        state = TorraState(self.path)
        state.update_settings({"theme": "light"})
        bad_updates = [
            {"unknown_key": 1},
            {"subtitle_langs": "eng"},          # string, not list
            {"subtitle_langs": ["eng", 42]},
            {"subtitle_langs": [""]},
            {"buffer_seconds": "60"},
            {"buffer_seconds": 60.0},
            {"buffer_seconds": True},           # bool is not an int here
            {"hwdec": 1},                       # int is not a bool here
            {"hwdec": "yes"},
            {"player": ""},
            {"player": None},
            {"theme": 3},
            "not-a-dict",
        ]
        for bad in bad_updates:
            with self.assertRaises(ValueError, msg=repr(bad)):
                state.update_settings(bad)
        self.assertEqual(state.settings["theme"], "light")
        self.assertEqual(TorraState(self.path).settings["theme"], "light")


class TestPersistence(TempStateTestCase):
    def test_persist_and_reload_everything(self):
        state = TorraState(self.path)
        state.update_settings({"buffer_seconds": 120, "theme": "light"})
        state.install_addon(
            "https://addons.example.invalid/x/manifest.json",
            client_factory=fake_factory(make_manifest()))
        state.register("gofur", PASSWORD)
        token = state.login("gofur", PASSWORD)

        reloaded = TorraState(self.path)
        self.assertEqual(reloaded.settings["buffer_seconds"], 120)
        self.assertEqual(reloaded.settings["theme"], "light")
        self.assertEqual([a["id"] for a in reloaded.addons()],
                         ["org.example.addon"])
        self.assertTrue(reloaded.has_users())
        # Session survives reload; password and token never hit the disk.
        self.assertEqual(reloaded.user_for_token(token),
                         {"username": "gofur"})
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn(PASSWORD, text)
        self.assertNotIn(token, text)
        # Atomic write: valid JSON, no temp files left behind.
        self.assertEqual(self.read_doc()["version"], 1)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_in_memory_state(self):
        state = TorraState()
        state.update_settings({"theme": "light"})
        self.assertEqual(state.settings["theme"], "light")
        self.assertFalse(state.has_users())
        self.assertFalse(self.path.exists())

    def test_corrupt_file_raises_and_is_not_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            TorraState(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{not json")

    def test_replace_retries_transient_windows_lock(self):
        # Windows: os.replace onto a file briefly held open (AV /
        # indexer scan) raises PermissionError (WinError 5/32) even
        # though it succeeds a moment later.  The save must retry.
        state = TorraState(self.path)
        real_replace = os.replace
        attempts = []

        def flaky(src, dst):
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(5, "Access is denied")
            return real_replace(src, dst)

        with mock.patch("torrent_player.state.os.replace", flaky):
            state.update_settings({"theme": "light"})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(TorraState(self.path).settings["theme"],
                         "light")

    def test_read_retries_transient_windows_lock(self):
        # Same transient lock on the read side: a scanner holding
        # the state file must not brick startup / a save's re-read.
        TorraState(self.path).update_settings({"theme": "light"})
        real_read_text = Path.read_text
        attempts = []

        def flaky(self_path, *args, **kwargs):
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(32, "file in use")
            return real_read_text(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky), \
                mock.patch("time.sleep") as sleep:
            reloaded = TorraState(self.path)
        self.assertEqual(reloaded.settings["theme"], "light")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_read_retry_window_is_long_and_final_failure_raises(self):
        # A lock that never clears still errors (not silently
        # treated as an empty state), after a window far longer
        # than the old ~2.7 s replace-only retry.
        TorraState(self.path).update_settings({"theme": "light"})
        attempts = []

        def locked(self_path, *args, **kwargs):
            attempts.append(1)
            raise PermissionError(32, "file in use")

        with mock.patch.object(Path, "read_text", locked), \
                mock.patch("time.sleep") as sleep:
            with self.assertRaises(PermissionError):
                TorraState(self.path)
        self.assertGreaterEqual(len(attempts), 11)
        self.assertEqual(sleep.call_count, len(attempts) - 1)
        self.assertGreater(
            sum(call.args[0] for call in sleep.call_args_list), 10)

    def test_replace_exhaustion_retries_tmp_unlink_and_keeps_old(self):
        # Replace never succeeds: the error propagates, the old
        # file is intact, and removing the temp file itself
        # retries past a transient lock instead of leaving a .tmp.
        state = TorraState(self.path)
        state.update_settings({"theme": "light"})
        replace_attempts = []
        unlink_attempts = []
        real_unlink = os.unlink

        def locked_replace(src, dst):
            replace_attempts.append(1)
            raise PermissionError(32, "file in use")

        def flaky_unlink(path):
            unlink_attempts.append(1)
            if len(unlink_attempts) <= 2:
                raise PermissionError(32, "file in use")
            return real_unlink(path)

        with mock.patch("torrent_player.state.os.replace",
                        locked_replace), \
                mock.patch("torrent_player.state.os.unlink",
                           flaky_unlink), \
                mock.patch("time.sleep"):
            with self.assertRaises(PermissionError):
                state.update_settings({"theme": "dark"})
        self.assertGreaterEqual(len(replace_attempts), 11)
        self.assertEqual(len(unlink_attempts), 3)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertEqual(TorraState(self.path).settings["theme"],
                         "light")

    def test_mkdir_and_mkstemp_retry_transient_windows_lock(self):
        # First save into a not-yet-existing directory: both the
        # mkdir and the temp-file creation retry a transient lock.
        state = TorraState(self.path)
        real_mkdir = Path.mkdir
        real_mkstemp = tempfile.mkstemp
        mkdir_attempts = []
        mkstemp_attempts = []

        def flaky_mkdir(self_path, *args, **kwargs):
            mkdir_attempts.append(1)
            if len(mkdir_attempts) <= 2:
                raise PermissionError(5, "Access is denied")
            return real_mkdir(self_path, *args, **kwargs)

        def flaky_mkstemp(*args, **kwargs):
            mkstemp_attempts.append(1)
            if len(mkstemp_attempts) <= 2:
                raise PermissionError(5, "Access is denied")
            return real_mkstemp(*args, **kwargs)

        with mock.patch.object(Path, "mkdir", flaky_mkdir), \
                mock.patch("torrent_player.state.tempfile.mkstemp",
                           flaky_mkstemp), \
                mock.patch("time.sleep"):
            state.update_settings({"theme": "light"})
        self.assertEqual(len(mkdir_attempts), 3)
        self.assertEqual(len(mkstemp_attempts), 3)
        self.assertEqual(TorraState(self.path).settings["theme"],
                         "light")

    def test_non_ascii_roundtrip_regardless_of_locale(self):
        # State is utf-8 on disk even where the locale encoding is
        # cp1252 (Windows default): a non-ascii player name and a
        # non-ascii foreign section survive a save/reload cycle.
        state = TorraState(self.path)
        state.update_settings({"player": "Pemutar \u2605 \u00b7 \u2026"})
        reloaded = TorraState(self.path)
        self.assertEqual(reloaded.settings["player"],
                         "Pemutar \u2605 \u00b7 \u2026")
        raw = self.path.read_bytes()
        self.assertIn("Pemutar \u2605".encode("utf-8"), raw)
        self.assertNotIn(b"\r\n", raw)  # no CRLF translation


class TestAddons(TempStateTestCase):
    def test_install_with_fake_factory(self):
        calls = []
        state = TorraState(self.path)
        entry = state.install_addon(
            "https://addons.example.invalid/x/manifest.json",
            client_factory=fake_factory(make_manifest(), calls))
        self.assertEqual(calls,
                         ["https://addons.example.invalid/x/manifest.json"])
        self.assertEqual(entry, {
            "id": "org.example.addon",
            "name": "Example Addon",
            "version": "1.0.0",
            "url": "https://addons.example.invalid/x",
            "manifest_url":
                "https://addons.example.invalid/x/manifest.json",
        })
        self.assertEqual(state.addons(), [entry])
        self.assertEqual(TorraState(self.path).addons(), [entry])
        # addons() hands out copies.
        state.addons()[0]["name"] = "mutated"
        self.assertEqual(state.addons()[0]["name"], "Example Addon")

    def test_install_default_factory_uses_addon_client(self):
        # No client_factory: the manifest is fetched for real through
        # torrent_player.addons.AddonClient (example addon, in-process).
        server = AddonServer(build_router())
        base = server.start()
        self.addCleanup(server.stop)
        state = TorraState(self.path)
        entry = state.install_addon(server.manifest_url)
        self.assertEqual(entry["id"], "org.torra.example.public-domain")
        self.assertEqual(entry["url"], base)
        self.assertEqual(entry["manifest_url"], server.manifest_url)
        self.assertEqual(TorraState(self.path).addons(), [entry])

    def test_install_dict_manifest_and_derived_urls(self):
        # A fake client without base_url/manifest_url, returning a plain
        # dict manifest: URLs derive from the install link.
        state = TorraState()
        entry = state.install_addon(
            "https://addons.example.invalid/y/manifest.json",
            client_factory=fake_factory(
                {"id": "org.example.y", "name": "Y", "version": "2.0"},
                with_urls=False))
        self.assertEqual(entry["url"], "https://addons.example.invalid/y")
        self.assertEqual(
            entry["manifest_url"],
            "https://addons.example.invalid/y/manifest.json")

    def test_install_dedupes_by_id_and_updates(self):
        state = TorraState(self.path)
        state.install_addon(
            "https://a.example.invalid/addon",
            client_factory=fake_factory(make_manifest(version="1.0.0")))
        entry = state.install_addon(
            "https://b.example.invalid/addon/manifest.json",
            client_factory=fake_factory(
                make_manifest(version="1.1.0", name="Renamed")))
        self.assertEqual(len(state.addons()), 1)
        self.assertEqual(entry["version"], "1.1.0")
        self.assertEqual(entry["name"], "Renamed")
        self.assertEqual(entry["url"], "https://b.example.invalid/addon")
        self.assertEqual(len(TorraState(self.path).addons()), 1)

    def test_install_invalid_manifest_stores_nothing(self):
        state = TorraState(self.path)
        with self.assertRaises(ValueError):
            state.install_addon(
                "https://a.example.invalid/addon",
                client_factory=fake_factory({"id": "x"}))  # no name/version
        with self.assertRaises(ValueError):
            state.install_addon("", client_factory=fake_factory(
                make_manifest()))
        self.assertEqual(state.addons(), [])

    def test_remove_addon_by_id_url_and_manifest_url(self):
        state = TorraState(self.path)
        for addon_id, host in (("org.example.a", "a"), ("org.example.b", "b"),
                               ("org.example.c", "c")):
            state.install_addon(
                f"https://{host}.example.invalid/addon",
                client_factory=fake_factory(
                    make_manifest(addon_id=addon_id)))
        self.assertTrue(state.remove_addon("org.example.a"))
        self.assertTrue(state.remove_addon(
            "https://b.example.invalid/addon/"))               # base + slash
        self.assertTrue(state.remove_addon(
            "https://c.example.invalid/addon/manifest.json"))  # manifest URL
        self.assertEqual(state.addons(), [])
        self.assertFalse(state.remove_addon("org.example.a"))   # already gone
        self.assertFalse(state.remove_addon("https://nope.invalid/x"))
        self.assertFalse(state.remove_addon(""))
        self.assertEqual(TorraState(self.path).addons(), [])


class TestAccounts(TempStateTestCase):
    def test_register_login_logout(self):
        state = TorraState(self.path)
        self.assertFalse(state.has_users())
        self.assertEqual(state.register("Gofur", PASSWORD),
                         {"username": "Gofur"})
        self.assertTrue(state.has_users())
        token = state.login("gofur", PASSWORD)  # case-insensitive username
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        self.assertEqual(state.user_for_token(token), {"username": "Gofur"})
        self.assertTrue(state.logout(token))
        self.assertIsNone(state.user_for_token(token))
        self.assertFalse(state.logout(token))       # already logged out
        self.assertIsNone(state.user_for_token("not-a-token"))
        self.assertIsNone(state.user_for_token(""))
        self.assertIsNone(state.user_for_token(None))

    def test_wrong_password_and_unknown_user(self):
        state = TorraState(self.path)
        state.register("gofur", PASSWORD)
        with self.assertRaises(ValueError):
            state.login("gofur", "wrong password")
        with self.assertRaises(ValueError):
            state.login("nobody", PASSWORD)
        with self.assertRaises(ValueError):
            state.login("gofur", "")

    def test_register_validation_and_duplicates(self):
        state = TorraState(self.path)
        state.register("gofur", PASSWORD)
        with self.assertRaises(ValueError):
            state.register("GOFUR", "another password")  # duplicate, any case
        for username, password in (("", PASSWORD), ("  ", PASSWORD),
                                   ("other", ""), (None, PASSWORD),
                                   ("other", None)):
            with self.assertRaises(ValueError, msg=repr((username, password))):
                state.register(username, password)
        self.assertTrue(TorraState(self.path).has_users())

    def test_password_stored_as_salted_pbkdf2_only(self):
        state = TorraState(self.path)
        state.register("alice", PASSWORD)
        state.register("bob", PASSWORD)  # same password, different salt
        users = self.read_doc()["users"]
        self.assertNotIn(PASSWORD, self.path.read_text(encoding="utf-8"))
        for record in users.values():
            self.assertEqual(record["algorithm"], "pbkdf2_sha256")
            self.assertGreaterEqual(record["iterations"], 100_000)
            self.assertTrue(record["salt"])
            self.assertTrue(record["password_hash"])
            self.assertNotIn("password", record)
        self.assertNotEqual(users["alice"]["salt"], users["bob"]["salt"])
        self.assertNotEqual(users["alice"]["password_hash"],
                            users["bob"]["password_hash"])


class TestBundle(TempStateTestCase):
    def populated_state(self):
        state = TorraState(self.path)
        state.update_settings({"theme": "light", "buffer_seconds": 45})
        state.install_addon(
            "https://a.example.invalid/addon",
            client_factory=fake_factory(make_manifest()))
        state.register("gofur", PASSWORD)
        token = state.login("gofur", PASSWORD)
        return state, token

    def test_export_bundle_has_no_secrets(self):
        state, token = self.populated_state()
        bundle = state.export_bundle()
        self.assertEqual(set(bundle), {"settings", "addons"})
        self.assertEqual(bundle["settings"]["theme"], "light")
        self.assertEqual([a["id"] for a in bundle["addons"]],
                         ["org.example.addon"])
        dumped = json.dumps(bundle)
        record = self.read_doc()["users"]["gofur"]
        for secret in (PASSWORD, token, record["password_hash"],
                       record["salt"], "gofur"):
            self.assertNotIn(secret, dumped)

    # Hand-built bundle in export shape: merge/replace semantics do not
    # need a real account, so skip the PBKDF2 cost here.
    BUNDLE = {
        "settings": {**DEFAULT_SETTINGS, "theme": "light",
                     "buffer_seconds": 45},
        "addons": [{"id": "org.example.addon", "name": "Example Addon",
                    "version": "1.0.0",
                    "url": "https://a.example.invalid/addon",
                    "manifest_url":
                        "https://a.example.invalid/addon/manifest.json"}],
    }

    def test_import_bundle_merge(self):
        bundle = json.loads(json.dumps(self.BUNDLE))

        target = TorraState()
        target.update_settings({"player": "vlc"})
        target.install_addon(
            "https://keep.example.invalid/addon",
            client_factory=fake_factory(
                make_manifest(addon_id="org.example.keep")))
        result = target.import_bundle(bundle)  # merge=True by default
        self.assertEqual(result["settings"]["theme"], "light")
        # The bundle carries full settings, so its values overlay...
        self.assertEqual(result["settings"]["player"],
                         DEFAULT_SETTINGS["player"])
        # ...but addons merge: the pre-existing one is kept.
        self.assertEqual({a["id"] for a in target.addons()},
                         {"org.example.addon", "org.example.keep"})
        self.assertFalse(target.has_users())  # accounts never travel
        # A partial bundle merges settings key-by-key, resetting nothing.
        target.import_bundle({"settings": {"theme": "dark"}})
        self.assertEqual(target.settings["theme"], "dark")
        self.assertEqual(target.settings["buffer_seconds"], 45)

    def test_import_bundle_replace(self):
        bundle = json.loads(json.dumps(self.BUNDLE))

        target = TorraState()
        target.update_settings({"player": "vlc", "hwdec": False})
        target.install_addon(
            "https://keep.example.invalid/addon",
            client_factory=fake_factory(
                make_manifest(addon_id="org.example.keep")))
        target.import_bundle(bundle, merge=False)
        self.assertEqual([a["id"] for a in target.addons()],
                         ["org.example.addon"])       # replaced wholesale
        self.assertEqual(target.settings["theme"], "light")
        self.assertEqual(target.settings["player"],
                         DEFAULT_SETTINGS["player"])   # back to default
        self.assertEqual(target.settings["hwdec"],
                         DEFAULT_SETTINGS["hwdec"])

    def test_import_bundle_ignores_account_material(self):
        target = TorraState()
        target.import_bundle({
            "settings": {"theme": "light"},
            "addons": [],
            "users": {"gofur": {"password_hash": "x", "salt": "y"}},
            "sessions": {"deadbeef": {"username": "gofur"}},
        })
        self.assertFalse(target.has_users())
        self.assertEqual(target.settings["theme"], "light")

    def test_import_invalid_bundle_changes_nothing(self):
        target = TorraState(self.path)
        target.update_settings({"theme": "light"})
        for bad in ("not-a-dict",
                    {"settings": {"buffer_seconds": 5}},
                    {"settings": {"nope": 1}},
                    {"addons": "not-a-list"},
                    {"addons": [{"id": "x"}]},          # incomplete entry
                    {"addons": [{"id": "x", "name": "X",
                                 "version": "1"}]}):    # no url at all
            with self.assertRaises(ValueError, msg=repr(bad)):
                target.import_bundle(bad)
        self.assertEqual(target.settings["theme"], "light")
        self.assertEqual(target.addons(), [])


class TestForeignSections(TempStateTestCase):
    FOREIGN = {
        "version": 1,
        "library": [{"item": {"id": "tt1", "type": "movie", "name": "Dune"},
                     "watchlist": True, "favorite": True,
                     "added_at": 1000.0}],
        "continue_watching": [
            {"item": {"id": "tt2", "type": "series", "name": "Severance"},
             "position_seconds": 600.0, "duration_seconds": 3000.0,
             "video_id": "tt2:1:1", "updated_at": 2000.0}],
        "some_future_section": {"kept": [1, 2, 3]},
    }

    def test_foreign_sections_survive_state_writes(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(self.FOREIGN), encoding="utf-8")

        state = TorraState(self.path)
        state.update_settings({"theme": "light"})
        state.install_addon(
            "https://a.example.invalid/addon",
            client_factory=fake_factory(make_manifest()))
        state.register("gofur", PASSWORD)
        token = state.login("gofur", PASSWORD)
        state.logout(token)
        state.remove_addon("org.example.addon")
        state.import_bundle({"settings": {"theme": "dark"}, "addons": []})

        doc = self.read_doc()
        self.assertEqual(doc["library"], self.FOREIGN["library"])
        self.assertEqual(doc["continue_watching"],
                         self.FOREIGN["continue_watching"])
        self.assertEqual(doc["some_future_section"],
                         self.FOREIGN["some_future_section"])
        self.assertEqual(doc["settings"]["theme"], "dark")

    def test_shares_one_file_with_catalog(self):
        dune = {"id": "tt1160419", "type": "movie", "name": "Dune"}
        state = TorraState(self.path)
        library = Library(self.path)
        continue_watching = ContinueWatching(self.path)

        state.update_settings({"theme": "light"})
        library.add(dune, favorite=True)               # catalog writes
        continue_watching.update(dune, 600, 3600)
        state.register("gofur", PASSWORD)              # state writes again
        state.install_addon(
            "https://a.example.invalid/addon",
            client_factory=fake_factory(make_manifest()))

        # Every owner still sees its own section, intact, in one file.
        self.assertEqual([i.name for i in Library(self.path).items()],
                         ["Dune"])
        self.assertEqual(
            ContinueWatching(self.path).resume_position("tt1160419"), 600)
        reloaded = TorraState(self.path)
        self.assertEqual(reloaded.settings["theme"], "light")
        self.assertTrue(reloaded.has_users())
        self.assertEqual(len(reloaded.addons()), 1)
        doc = self.read_doc()
        for section in ("settings", "addons", "users", "sessions",
                        "library", "continue_watching"):
            self.assertIn(section, doc)


if __name__ == "__main__":
    unittest.main()
