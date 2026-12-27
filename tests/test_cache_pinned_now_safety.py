"""Cache Pinned Now publishes through a partial name and skips playing files.

Plex reads the share through shfs, which prefers the pool copy, so a pinned
file must never be visible on the cache under its real name while it is
still being copied (#207). And a file someone is watching stays put until
playback stops, as in a normal run.
"""

import os
import sys
from types import SimpleNamespace

import pytest

from core.file_operations import get_partial_cache_path


@pytest.fixture
def dirs(tmp_path):
    cache = tmp_path / "cache" / "media" / "Movies"
    array = tmp_path / "array" / "media" / "Movies"
    cache.mkdir(parents=True)
    array.mkdir(parents=True)
    return tmp_path, cache, array


def _make_service(tmp_path, pinned, playing=(), settings=None):
    from web.services.maintenance_service import MaintenanceService

    svc = MaintenanceService.__new__(MaintenanceService)
    svc._get_pinned_cache_paths = lambda: set(pinned)
    svc._cache_to_array_path = lambda p: p.replace(
        str(tmp_path / "cache"), str(tmp_path / "array"))
    svc._playing_cache_paths = lambda: set(playing)
    svc._load_settings = lambda: dict(settings or {})
    svc.excluded = []
    svc.timestamped = []
    svc._batch_add_to_exclude = lambda paths: svc.excluded.extend(paths)
    svc.inodes = {}

    def add_to_timestamps(paths, original_inodes=None):
        svc.timestamped.extend(paths)
        svc.inodes.update(original_inodes or {})

    svc._batch_add_to_timestamps = add_to_timestamps
    return svc


def _pinned_movie(cache, array, name, size=4096):
    (array / name).write_bytes(b"m" * size)
    return str(cache / name), str(array / name)


@pytest.mark.parametrize("workers", [1, 2])
class TestPublishThroughPartial:
    def test_real_name_appears_only_once_complete(self, dirs, workers, monkeypatch):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path])
        seen = []
        real_copy = svc._copy_with_progress

        def watching_copy(src, dst, cb=None):
            real_copy(src, dst, cb)
            seen.append((dst, os.path.exists(cache_path)))

        monkeypatch.setattr(svc, "_copy_with_progress", watching_copy)

        result = svc.cache_pinned(max_workers=workers)

        assert seen == [(get_partial_cache_path(cache_path), False)]
        assert os.path.basename(seen[0][0]).startswith(".")
        assert result.success and result.affected_paths == [cache_path]
        assert os.path.getsize(cache_path) == 4096
        assert not os.path.exists(get_partial_cache_path(cache_path))
        assert os.path.exists(array_path + ".plexcached") and not os.path.exists(array_path)
        assert svc.excluded == [cache_path]

    def test_size_mismatch_leaves_nothing_on_cache(self, dirs, workers, monkeypatch):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path])

        def short_copy(src, dst, cb=None):
            with open(dst, "wb") as f:
                f.write(b"m" * 10)

        monkeypatch.setattr(svc, "_copy_with_progress", short_copy)

        result = svc.cache_pinned(max_workers=workers)

        assert not result.success
        assert any("Size mismatch" in e for e in result.errors)
        assert not os.path.exists(cache_path)
        assert not os.path.exists(get_partial_cache_path(cache_path))
        assert os.path.exists(array_path)
        assert svc.excluded == []

    def test_failed_copy_removes_the_partial(self, dirs, workers, monkeypatch):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path])

        def failing_copy(src, dst, cb=None):
            with open(dst, "wb") as f:
                f.write(b"m" * 100)
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(svc, "_copy_with_progress", failing_copy)

        result = svc.cache_pinned(max_workers=workers)

        assert not result.success
        assert not os.path.exists(cache_path)
        assert not os.path.exists(get_partial_cache_path(cache_path))
        assert os.path.exists(array_path)


class TestSkipPlaying:
    @pytest.mark.parametrize("workers", [1, 2])
    def test_playing_file_is_left_alone(self, dirs, workers):
        tmp_path, cache, array = dirs
        playing_cache, playing_array = _pinned_movie(cache, array, "Playing.mkv")
        other_cache, _ = _pinned_movie(cache, array, "Other.mkv")
        svc = _make_service(tmp_path, [playing_cache, other_cache], playing=[playing_cache])

        result = svc.cache_pinned(max_workers=workers)

        assert result.success
        assert result.affected_paths == [other_cache]
        assert result.message == "Cached 1 pinned file(s), 1 skipped while playing"
        assert os.path.exists(playing_array)
        assert not os.path.exists(playing_array + ".plexcached")
        assert not os.path.exists(playing_cache)

    def test_only_playing_files_missing(self, dirs):
        tmp_path, cache, array = dirs
        playing_cache, playing_array = _pinned_movie(cache, array, "Playing.mkv")
        svc = _make_service(tmp_path, [playing_cache], playing=[playing_cache])

        result = svc.cache_pinned()

        assert result.success and result.affected_count == 0
        assert result.message == "Cached 0 pinned file(s), 1 skipped while playing"
        assert os.path.exists(playing_array)

    def test_dry_run_counts_the_skip(self, dirs):
        tmp_path, cache, array = dirs
        playing_cache, _ = _pinned_movie(cache, array, "Playing.mkv")
        other_cache, _ = _pinned_movie(cache, array, "Other.mkv")
        svc = _make_service(tmp_path, [playing_cache, other_cache], playing=[playing_cache])

        result = svc.cache_pinned(dry_run=True)

        assert result.affected_count == 1
        assert result.message == "Would cache 1 pinned file(s), 1 skipped while playing"

    def test_nothing_missing_skips_the_session_check(self, dirs):
        tmp_path, cache, array = dirs
        cache_path, _ = _pinned_movie(cache, array, "Movie.mkv")
        open(cache_path, "wb").close()
        svc = _make_service(tmp_path, [cache_path])
        svc._playing_cache_paths = lambda: pytest.fail("asked Plex with nothing to copy")

        assert "already on cache" in svc.cache_pinned().message


needs_symlink = pytest.mark.skipif(os.name == "nt", reason="symlinks need Unix or developer mode")


@pytest.mark.parametrize("workers", [1, 2])
class TestArrayOriginal:
    """What happens to the array file follows the settings a normal run uses."""

    def test_backups_off_deletes_the_original(self, dirs, workers):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path], settings={"create_plexcached_backups": False})

        assert svc.cache_pinned(max_workers=workers).affected_paths == [cache_path]
        assert os.path.getsize(cache_path) == 4096
        assert os.listdir(array) == []

    def test_backups_off_keeps_the_original_when_the_copy_fails(self, dirs, workers, monkeypatch):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path], settings={"create_plexcached_backups": False})
        monkeypatch.setattr(svc, "_copy_with_progress",
                            lambda src, dst, cb=None: open(dst, "wb").close())

        assert not svc.cache_pinned(max_workers=workers).success
        assert os.path.getsize(array_path) == 4096
        assert os.listdir(cache) == []

    def test_hard_linked_file_is_skipped_by_default(self, dirs, workers):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        os.link(array_path, tmp_path / "seed.mkv")
        svc = _make_service(tmp_path, [cache_path])

        result = svc.cache_pinned(max_workers=workers)

        assert result.success and result.affected_paths == []
        assert result.message == "Cached 0 pinned file(s), 1 skipped (hard-linked)"
        assert os.path.exists(array_path) and not os.path.exists(cache_path)

    def test_hard_linked_file_set_to_move_keeps_the_seed(self, dirs, workers):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        seed = tmp_path / "seed.mkv"
        os.link(array_path, seed)
        svc = _make_service(tmp_path, [cache_path], settings={"hardlinked_files": "move"})

        assert svc.cache_pinned(max_workers=workers).affected_paths == [cache_path]
        assert os.listdir(array) == []  # no .plexcached: the seed is the array copy
        assert seed.stat().st_size == 4096
        assert svc.inodes == {cache_path: seed.stat().st_ino}

    def test_name_too_long_for_a_backup_is_skipped(self, dirs, workers, monkeypatch):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "A long name.mkv")
        monkeypatch.setattr("web.services.maintenance_service.name_max", lambda d: 20)
        svc = _make_service(tmp_path, [cache_path])

        result = svc.cache_pinned(max_workers=workers)

        assert result.message == (
            "Cached 0 pinned file(s), 1 skipped (name too long for a .plexcached backup)")
        assert os.path.exists(array_path) and not os.path.exists(cache_path)

    @needs_symlink
    @pytest.mark.parametrize("use_symlinks", [False, True])
    def test_symlink_is_not_kept_as_a_backup(self, dirs, workers, use_symlinks):
        tmp_path, cache, array = dirs
        target = tmp_path / "old-cache.mkv"
        target.write_bytes(b"m" * 4096)
        cache_path, array_path = str(cache / "Movie.mkv"), str(array / "Movie.mkv")
        os.symlink(target, array_path)
        svc = _make_service(tmp_path, [cache_path], settings={"use_symlinks": use_symlinks})

        assert svc.cache_pinned(max_workers=workers).affected_paths == [cache_path]
        assert target.exists() and not os.path.islink(cache_path)
        assert not os.path.lexists(array_path + ".plexcached")
        assert os.path.lexists(array_path) is use_symlinks
        if use_symlinks:
            assert os.readlink(array_path) == cache_path

    @needs_symlink
    def test_use_symlinks_links_the_original_location(self, dirs, workers):
        tmp_path, cache, array = dirs
        cache_path, array_path = _pinned_movie(cache, array, "Movie.mkv")
        svc = _make_service(tmp_path, [cache_path], settings={"use_symlinks": True})

        svc.cache_pinned(max_workers=workers)

        assert os.readlink(array_path) == cache_path
        assert os.path.getsize(array_path + ".plexcached") == 4096


class TestArrayOriginalPath:
    """A /mnt/user/ path shows the cache copy, so it is never renamed or deleted."""

    def _with_paths(self, monkeypatch, *paths):
        monkeypatch.setattr(os.path, "exists", lambda p: p in paths)
        monkeypatch.setattr(os.path, "isfile", lambda p: p in paths)

    def _original(self, path):
        from web.services.maintenance_service import MaintenanceService
        return MaintenanceService._array_original(path)

    def test_array_direct_path_is_used_as_is(self):
        assert self._original("/mnt/user0/M/a.mkv") == "/mnt/user0/M/a.mkv"

    def test_user_path_becomes_the_array_file(self, monkeypatch):
        self._with_paths(monkeypatch, "/mnt/user0", "/mnt/user0/M/a.mkv")
        assert self._original("/mnt/user/M/a.mkv") == "/mnt/user0/M/a.mkv"

    def test_no_array_file_means_nothing_to_settle(self, monkeypatch):
        self._with_paths(monkeypatch, "/mnt/user0")
        assert self._original("/mnt/user/M/a.mkv") is None

    def test_user0_not_mounted_is_refused(self, monkeypatch):
        self._with_paths(monkeypatch)
        with pytest.raises(IOError, match="/mnt/user0"):
            self._original("/mnt/user/M/a.mkv")


def test_hard_link_inode_is_stored_for_the_move_back(tmp_path):
    from core.file_operations import CacheTimestampTracker
    from web.services.maintenance_service import MaintenanceService

    svc = MaintenanceService.__new__(MaintenanceService)
    svc.timestamps_file = tmp_path / "timestamps.json"
    svc._batch_add_to_timestamps(["/c/a.mkv", "/c/b.mkv"], {"/c/a.mkv": 42})

    tracker = CacheTimestampTracker(str(svc.timestamps_file))
    assert tracker.get_original_inode("/c/a.mkv") == 42
    assert tracker.get_original_inode("/c/b.mkv") is None


def _part(path):
    return SimpleNamespace(file=path)


def _item(*paths):
    return SimpleNamespace(media=[SimpleNamespace(parts=[_part(p) for p in paths])])


class TestPlayingCachePaths:
    @pytest.fixture
    def svc(self, tmp_path, monkeypatch):
        from web.services.maintenance_service import MaintenanceService

        svc = MaintenanceService.__new__(MaintenanceService)
        svc.settings_file = tmp_path / "plexcache_settings.json"
        svc._load_settings = lambda: {"path_mappings": [
            {"plex_path": "/data/movies", "cache_path": "/mnt/cache/media/Movies", "enabled": True},
        ]}
        self.jellyfin_enabled = False
        self.jellyfin_paths = []
        test = self

        class FakeConfig:
            def __init__(self, path):
                assert path == str(svc.settings_file)
                self.plex = SimpleNamespace(plex_url="http://plex:32400", plex_token="t")
                self.jellyfin = SimpleNamespace(enabled=test.jellyfin_enabled, url="http://jf",
                                                api_key="k", path_mappings={})

            def load_config(self, persist_updates=True):
                assert persist_updates is False

        class FakeJellyfin:
            def __init__(self, **kwargs):
                pass

            def get_active_sessions(self):
                return SimpleNamespace(count=len(test.jellyfin_paths), paths=test.jellyfin_paths)

        self.sessions = []
        self.items = {}

        class FakePlex:
            def __init__(self, url, token, timeout=None):
                pass

            def sessions(self):
                if isinstance(test.sessions, Exception):
                    raise test.sessions
                return test.sessions

            def fetchItem(self, key):
                return test.items[key]

        monkeypatch.setattr("core.config.ConfigManager", FakeConfig)
        monkeypatch.setattr("core.jellyfin_api.JellyfinManager", FakeJellyfin)
        monkeypatch.setitem(sys.modules, "plexapi.server", SimpleNamespace(PlexServer=FakePlex))
        return svc

    def test_session_files_map_to_cache_paths(self, svc):
        self.sessions = [_item("/data/movies/A/A.mkv")]
        assert svc._playing_cache_paths() == {"/mnt/cache/media/Movies/A/A.mkv"}

    def test_session_without_parts_uses_its_item(self, svc):
        self.sessions = [SimpleNamespace(media=[], ratingKey="42")]
        self.items = {42: _item("/data/movies/B/B.mkv")}
        assert svc._playing_cache_paths() == {"/mnt/cache/media/Movies/B/B.mkv"}

    def test_unmapped_path_is_ignored(self, svc):
        self.sessions = [_item("/elsewhere/C.mkv")]
        assert svc._playing_cache_paths() == set()

    def test_plex_failure_still_asks_jellyfin(self, svc, caplog):
        self.sessions = ConnectionError("Plex is down")
        self.jellyfin_enabled = True
        self.jellyfin_paths = ["/data/movies/D/D.mkv"]
        assert svc._playing_cache_paths() == {"/mnt/cache/media/Movies/D/D.mkv"}
        assert "Could not check what Plex is playing" in caplog.text

    def test_unloadable_settings_mean_nothing_playing(self, svc, monkeypatch, caplog):
        def broken(path):
            raise FileNotFoundError(path)

        monkeypatch.setattr("core.config.ConfigManager", broken)
        assert svc._playing_cache_paths() == set()
        assert "Could not load settings" in caplog.text
