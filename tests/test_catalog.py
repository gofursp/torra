import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from torrent_player.catalog import (
    CatalogItem,
    CatalogService,
    ContinueWatching,
    InMemoryCatalogSource,
    Library,
)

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


# addon-style meta dicts, as a real addon would return them.
DUNE = {"id": "tt1160419", "type": "movie", "name": "Dune",
        "poster": "https://img/dune.jpg", "releaseInfo": "2021",
        "genres": ["Sci-Fi", "Adventure"]}
DUNE2 = {"id": "tt15239678", "type": "movie", "name": "Dune: Part Two",
         "poster": "https://img/dune2.jpg", "year": 2024,
         "genres": ["Sci-Fi"]}
SEVERANCE = {"id": "tt11280740", "type": "series", "name": "Severance",
             "releaseInfo": "2022-2025", "genre": ["Drama", "Sci-Fi"]}
OLD = {"id": "tt0000001", "type": "movie", "name": "Old Drama",
       "year": 1975, "genres": ["Drama"]}
ALL = [DUNE, DUNE2, SEVERANCE, OLD]


class FakeAddon:
    """Minimal addon source: returns raw dicts, ignores filter hints,
    includes a duplicate and a malformed entry."""

    def browse(self, type=None, genre=None):
        return ALL + [dict(DUNE), {"id": "", "type": "movie", "name": "Broken"}]

    def search(self, query, type=None):
        # Fuzzy on purpose: result need not contain the query substring.
        return [d for d in ALL if query.casefold() in d["name"].casefold()]


class BrowseOnlyAddon:
    def browse(self, type=None, genre=None):
        return ALL


class BrokenAddon:
    def browse(self, type=None, genre=None):
        raise RuntimeError("addon offline")

    def search(self, query, type=None):
        raise RuntimeError("addon offline")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        self.now += 10.0
        return self.now


def names(items):
    return [i.name for i in items]


class TestCatalogItem(unittest.TestCase):
    def test_normalizes_addon_dict(self):
        item = CatalogItem.from_dict(SEVERANCE)
        self.assertEqual(item.year, 2022)               # releaseInfo range
        self.assertEqual(item.genres, ("Drama", "Sci-Fi"))  # singular genre
        self.assertIsNone(item.poster)

    def test_normalizes_fields(self):
        item = CatalogItem(id=" tt1 ", type="Movie", name=" X ",
                           poster="", year="1999", genres="Drama, drama/Action")
        self.assertEqual((item.id, item.type, item.name), ("tt1", "movie", "X"))
        self.assertIsNone(item.poster)
        self.assertEqual(item.year, 1999)
        self.assertEqual(item.genres, ("Drama", "Action"))

    def test_roundtrip_and_invalid(self):
        item = CatalogItem.from_dict(DUNE)
        self.assertEqual(CatalogItem.from_dict(item.to_dict()), item)
        self.assertIs(CatalogItem.from_dict(item), item)
        with self.assertRaises(ValueError):
            CatalogItem(id="", type="movie", name="X")
        with self.assertRaises(ValueError):
            CatalogItem.from_dict({"type": "movie", "name": "No id"})


class TestBrowseSearch(unittest.TestCase):
    def setUp(self):
        self.service = CatalogService(sources=[FakeAddon()])

    def test_browse_dedupes_and_skips_malformed(self):
        self.assertEqual(names(self.service.browse()),
                         ["Dune", "Dune: Part Two", "Severance", "Old Drama"])

    def test_browse_filters(self):
        self.assertEqual(names(self.service.browse(type="series")), ["Severance"])
        self.assertEqual(names(self.service.browse(genre="sci-fi")),
                         ["Dune", "Dune: Part Two", "Severance"])
        self.assertEqual(names(self.service.browse(type="movie", genre="Drama")),
                         ["Old Drama"])
        self.assertEqual(names(self.service.browse(year=2024)), ["Dune: Part Two"])

    def test_browse_sort_and_pagination(self):
        self.assertEqual(names(self.service.browse(sort="year_desc")),
                         ["Dune: Part Two", "Severance", "Dune", "Old Drama"])
        self.assertEqual(names(self.service.browse(sort="name", skip=1, limit=2)),
                         ["Dune: Part Two", "Old Drama"])
        with self.assertRaises(ValueError):
            self.service.browse(sort="rating")
        with self.assertRaises(ValueError):
            self.service.browse(limit=0)

    def test_search(self):
        self.assertEqual(names(self.service.search("dune")),
                         ["Dune", "Dune: Part Two"])
        self.assertEqual(self.service.search("dune", type="series"), [])
        self.assertEqual(self.service.search("  "), [])
        self.assertEqual(names(self.service.search("dune", limit=1)), ["Dune"])

    def test_search_fallback_without_search_method(self):
        service = CatalogService(sources=[BrowseOnlyAddon()])
        self.assertEqual(names(service.search("SEVER")), ["Severance"])

    def test_multiple_sources_merge_and_dedupe(self):
        service = CatalogService(
            sources=[InMemoryCatalogSource([DUNE]),
                     InMemoryCatalogSource([DUNE, SEVERANCE])])
        self.assertEqual(names(service.browse()), ["Dune", "Severance"])

    def test_broken_source_skipped_unless_strict(self):
        service = CatalogService(sources=[BrokenAddon(), FakeAddon()])
        self.assertEqual(len(service.browse()), 4)
        strict = CatalogService(sources=[BrokenAddon()], strict=True)
        with self.assertRaises(RuntimeError):
            strict.browse()

    def test_in_memory_source_search_ranking(self):
        source = InMemoryCatalogSource([
            {"id": "1", "type": "movie", "name": "The Dune Sea"},
            {"id": "2", "type": "movie", "name": "Dune"},
        ])
        self.assertEqual(names(source.search("dune")), ["Dune", "The Dune Sea"])


class TempStateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(_cleanup_temp_dir, self._tmp)
        self.path = Path(self._tmp.name) / "nested" / "state.json"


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


class TestWindowsLockRetry(TempStateTestCase):
    def test_read_retries_transient_windows_lock(self):
        # A scanner briefly holding the state file must not brick
        # loading the library.
        Library(self.path).add(DUNE)
        real_read_text = Path.read_text
        attempts = []

        def flaky(self_path, *args, **kwargs):
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(32, "file in use")
            return real_read_text(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky), \
                mock.patch("time.sleep") as sleep:
            reloaded = Library(self.path)
        self.assertEqual(names(reloaded.items()), ["Dune"])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleep.call_count, 2)

    def test_read_retry_window_is_long_and_final_failure_raises(self):
        # A lock that never clears still errors (not silently
        # treated as an empty library), after a window far longer
        # than the old ~2.7 s replace-only retry.
        Library(self.path).add(DUNE)
        attempts = []

        def locked(self_path, *args, **kwargs):
            attempts.append(1)
            raise PermissionError(32, "file in use")

        with mock.patch.object(Path, "read_text", locked), \
                mock.patch("time.sleep") as sleep:
            with self.assertRaises(PermissionError):
                Library(self.path)
        self.assertGreaterEqual(len(attempts), 11)
        self.assertEqual(sleep.call_count, len(attempts) - 1)
        self.assertGreater(
            sum(call.args[0] for call in sleep.call_args_list), 10)

    def test_replace_retries_transient_windows_lock(self):
        lib = Library(self.path)
        real_replace = os.replace
        attempts = []

        def flaky(src, dst):
            attempts.append(1)
            if len(attempts) <= 2:
                raise PermissionError(5, "Access is denied")
            return real_replace(src, dst)

        with mock.patch("torrent_player.catalog.os.replace", flaky), \
                mock.patch("time.sleep"):
            lib.add(DUNE)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(names(Library(self.path).items()), ["Dune"])

    def test_replace_exhaustion_retries_tmp_unlink_and_keeps_old(self):
        # Replace never succeeds: the error propagates, the old
        # file is intact, and removing the temp file itself
        # retries past a transient lock instead of leaving a .tmp.
        lib = Library(self.path)
        lib.add(DUNE)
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

        with mock.patch("torrent_player.catalog.os.replace",
                        locked_replace), \
                mock.patch("torrent_player.catalog.os.unlink",
                           flaky_unlink), \
                mock.patch("time.sleep"):
            with self.assertRaises(PermissionError):
                lib.add(SEVERANCE)
        self.assertGreaterEqual(len(replace_attempts), 11)
        self.assertEqual(len(unlink_attempts), 3)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertEqual(names(Library(self.path).items()), ["Dune"])

    def test_mkdir_and_mkstemp_retry_transient_windows_lock(self):
        # First save into a not-yet-existing directory: both the
        # mkdir and the temp-file creation retry a transient lock.
        lib = Library(self.path)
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
                mock.patch("torrent_player.catalog.tempfile.mkstemp",
                           flaky_mkstemp), \
                mock.patch("time.sleep"):
            lib.add(DUNE)
        self.assertEqual(len(mkdir_attempts), 3)
        self.assertEqual(len(mkstemp_attempts), 3)
        self.assertEqual(names(Library(self.path).items()), ["Dune"])


class TestLibrary(TempStateTestCase):
    def test_add_flags_and_filters(self):
        lib = Library(self.path, clock=FakeClock())
        lib.add(DUNE)                                # watchlist only
        lib.add(SEVERANCE, watchlist=True, favorite=True)
        lib.add(OLD, watchlist=False, favorite=True)  # favorite only
        self.assertEqual(names(lib.watchlist()), ["Severance", "Dune"])
        self.assertEqual(names(lib.favorites()), ["Old Drama", "Severance"])
        self.assertEqual(names(lib.items(type="movie")), ["Old Drama", "Dune"])
        self.assertTrue(lib.in_watchlist("tt1160419"))
        self.assertTrue(lib.is_favorite(SEVERANCE))
        self.assertIn("tt0000001", lib)
        self.assertEqual(len(lib), 3)
        with self.assertRaises(ValueError):
            lib.add(DUNE, watchlist=False, favorite=False)

    def test_readd_merges_flags_keeps_order(self):
        lib = Library(self.path, clock=FakeClock())
        lib.add(DUNE)
        lib.add(SEVERANCE)
        lib.add(DUNE, watchlist=False, favorite=True)
        self.assertTrue(lib.in_watchlist(DUNE))
        self.assertTrue(lib.is_favorite(DUNE))
        self.assertEqual(names(lib.items()), ["Severance", "Dune"])

    def test_toggle_and_remove(self):
        lib = Library(self.path)
        self.assertTrue(lib.toggle_favorite(DUNE))
        self.assertTrue(lib.is_favorite(DUNE))
        self.assertFalse(lib.toggle_favorite(DUNE))  # last flag -> gone
        self.assertNotIn("tt1160419", lib)
        lib.add(DUNE)
        lib.set_watchlist(DUNE, False)               # last flag -> gone
        self.assertEqual(len(lib), 0)
        lib.add(DUNE)
        self.assertTrue(lib.remove("tt1160419", type="movie"))
        self.assertFalse(lib.remove("tt1160419"))

    def test_persist_and_reload(self):
        lib = Library(self.path, clock=FakeClock())
        lib.add(DUNE, favorite=True)
        lib.add(SEVERANCE)
        reloaded = Library(self.path)
        self.assertEqual(names(reloaded.items()), ["Severance", "Dune"])
        self.assertTrue(reloaded.is_favorite(DUNE))
        # Atomic write: valid JSON, versioned, no temp files left behind.
        doc = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(doc["version"], 1)
        self.assertEqual(len(doc["library"]), 2)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_remove_persists(self):
        lib = Library(self.path)
        lib.add(DUNE)
        lib.remove(DUNE)
        self.assertEqual(len(Library(self.path)), 0)

    def test_in_memory(self):
        lib = Library()
        lib.add(DUNE)
        self.assertEqual(len(lib), 1)
        self.assertFalse(self.path.exists())


class TestContinueWatching(TempStateTestCase):
    def test_update_progress_and_resume(self):
        cw = ContinueWatching(self.path, clock=FakeClock())
        entry = cw.update(DUNE, 1800, 3600)
        self.assertEqual(entry.progress, 0.5)
        self.assertEqual(entry.remaining_seconds, 1800)
        self.assertEqual(cw.resume_position("tt1160419"), 1800)
        self.assertIn(DUNE, cw)

    def test_newest_first_and_update_moves_to_front(self):
        cw = ContinueWatching(self.path, clock=FakeClock())
        cw.update(DUNE, 100, 3600)
        cw.update(SEVERANCE, 200, 3000, video_id="tt11280740:1:2")
        cw.update(OLD, 300, 3600)
        self.assertEqual(names(cw.items()),
                         ["Old Drama", "Severance", "Dune"])
        cw.update(DUNE, 900, 3600)  # rewatching Dune moves it to front
        self.assertEqual(names(cw.items()),
                         ["Dune", "Old Drama", "Severance"])
        self.assertEqual(cw.resume_position(DUNE), 900)
        self.assertEqual(cw.get(SEVERANCE).video_id, "tt11280740:1:2")

    def test_finished_over_95_percent_removed(self):
        cw = ContinueWatching(self.path)
        cw.update(DUNE, 100, 3600)
        self.assertIsNone(cw.update(DUNE, 3457, 3600))  # >95% -> finished
        self.assertNotIn(DUNE, cw)
        self.assertIsNone(cw.resume_position(DUNE))
        # Exactly 95% is kept.
        entry = cw.update(DUNE, 3420, 3600)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.progress, 0.95)

    def test_zero_position_and_invalid(self):
        cw = ContinueWatching(self.path)
        cw.update(DUNE, 100, 3600)
        self.assertIsNone(cw.update(DUNE, 0, 3600))
        self.assertEqual(len(cw), 0)
        with self.assertRaises(ValueError):
            cw.update(DUNE, -5, 3600)

    def test_unknown_duration_kept(self):
        cw = ContinueWatching(self.path)
        entry = cw.update(DUNE, 99999)  # no duration: cannot auto-finish
        self.assertIsNone(entry.progress)
        self.assertEqual(cw.resume_position(DUNE), 99999)

    def test_persist_and_reload(self):
        cw = ContinueWatching(self.path, clock=FakeClock())
        cw.update(DUNE, 1800, 3600)
        cw.update(SEVERANCE, 600, 3000, video_id="tt11280740:1:1")
        reloaded = ContinueWatching(self.path)
        self.assertEqual(names(reloaded.items()), ["Severance", "Dune"])
        self.assertEqual(reloaded.resume_position(DUNE), 1800)
        self.assertEqual(reloaded.get(SEVERANCE).video_id, "tt11280740:1:1")
        reloaded.mark_finished(DUNE)
        self.assertEqual(names(ContinueWatching(self.path).items()),
                         ["Severance"])


class TestSharedStorage(TempStateTestCase):
    def test_library_and_continue_share_one_file(self):
        service = CatalogService(sources=[FakeAddon()],
                                 storage_path=self.path, clock=FakeClock())
        service.library.add(DUNE, favorite=True)
        service.continue_watching.update(SEVERANCE, 600, 3000)
        # Both sections survive in the single file, across instances.
        self.assertEqual(names(Library(self.path).items()), ["Dune"])
        self.assertEqual(names(ContinueWatching(self.path).items()),
                         ["Severance"])
        doc = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIn("library", doc)
        self.assertIn("continue_watching", doc)

    def test_separate_instances_preserve_each_others_section(self):
        lib = Library(self.path)
        cw = ContinueWatching(self.path)
        lib.add(DUNE)
        cw.update(SEVERANCE, 600, 3000)   # must not wipe the library
        lib.add(OLD)                       # must not wipe continue-watching
        self.assertEqual(names(Library(self.path).items()),
                         ["Old Drama", "Dune"])
        self.assertEqual(names(ContinueWatching(self.path).items()),
                         ["Severance"])

    def test_corrupt_file_raises_and_is_not_overwritten(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            Library(self.path)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{not json")


if __name__ == "__main__":
    unittest.main()
