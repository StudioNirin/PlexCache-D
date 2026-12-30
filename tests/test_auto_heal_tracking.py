"""Background auto-heal of stale tracking entries.

Media deleted or replaced outside PlexCache leaves exclude-list and
timestamps.json entries pointing at files that are gone. The CLI run only
cleans them at its start, so the dashboard showed tracking warnings for up to
a day. auto_heal_stale_entries() clears them from the 5-minute background
refresh — after a grace period, and never when the cache looks unmounted or a
run is moving files.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

GRACE = 30 * 60
_current = {}  # service under test, for the get_cache_service patch


def _make_service(tmp_path, extra_settings=None):
    cache_root = tmp_path / "cache" / "Movies"
    array_root = tmp_path / "user" / "Movies"
    cache_root.mkdir(parents=True)
    array_root.mkdir(parents=True)
    settings = {
        "path_mappings": [{
            "name": "Movies",
            "cache_path": str(cache_root),
            "real_path": str(array_root),
            "cacheable": True,
            "enabled": True,
        }],
        "auto_heal_tracking": True,
    }
    settings.update(extra_settings or {})
    settings_file = tmp_path / "plexcache_settings.json"
    settings_file.write_text(json.dumps(settings), encoding="utf-8")

    (tmp_path / "data").mkdir()
    with patch("web.services.maintenance_service.SETTINGS_FILE", settings_file), \
         patch("web.services.maintenance_service.CONFIG_DIR", tmp_path), \
         patch("web.services.maintenance_service.DATA_DIR", tmp_path / "data"):
        from web.services.maintenance_service import MaintenanceService
        svc = MaintenanceService()
    svc.settings_file = settings_file
    svc.exclude_file = tmp_path / "plexcache_cached_files.txt"
    svc.timestamps_file = tmp_path / "data" / "timestamps.json"
    svc._get_pinned_cache_paths = MagicMock(return_value=set())
    svc.get_released_files = MagicMock(return_value=set())
    svc._record_auto_heal = MagicMock()
    from web.services.cache_service import CacheService
    cache_svc = object.__new__(CacheService)
    cache_svc.settings_file = settings_file
    cache_svc.ondeck_file = tmp_path / "data" / "ondeck_tracker.json"
    svc.test_cache_service = cache_svc
    _current["svc"] = svc
    return svc, cache_root


def _populate(svc, cache_root, present, gone):
    """Write tracking files listing present + gone; create only present files."""
    paths = []
    for name in present:
        p = cache_root / name
        p.write_text("x")
        paths.append(str(p))
    for name in gone:
        paths.append(str(cache_root / name))
    svc.exclude_file.write_text("".join(p + "\n" for p in paths), encoding="utf-8")
    svc.timestamps_file.write_text(
        json.dumps({p: {"cached_at": "2026-11-01T00:00:00"} for p in paths}),
        encoding="utf-8")
    return [str(cache_root / n) for n in gone]


@pytest.fixture
def idle_runners():
    runner = MagicMock(is_running=False)
    with patch("web.services.get_operation_runner", return_value=runner), \
         patch("web.services.cache_service.get_cache_service",
               side_effect=lambda: _current["svc"].test_cache_service), \
         patch("web.services.get_maintenance_runner", return_value=runner):
        yield runner


def _exclude_lines(svc):
    return [l for l in svc.exclude_file.read_text().splitlines() if l]


def _timestamp_keys(svc):
    return set(json.loads(svc.timestamps_file.read_text()))


class TestGracePeriod:

    def test_first_sighting_removes_nothing(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"], ["gone.mkv"])

        assert svc.auto_heal_stale_entries(now=1000.0) == {"exclude": 0, "timestamps": 0}
        assert len(_exclude_lines(svc)) == 4

    def test_removed_once_stale_for_the_grace_period(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        gone = _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"], ["gone.mkv"])

        svc.auto_heal_stale_entries(now=1000.0)
        assert svc.auto_heal_stale_entries(now=1000.0 + GRACE - 1)["exclude"] == 0
        removed = svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        assert removed == {"exclude": 1, "timestamps": 1}
        assert gone[0] not in _exclude_lines(svc)
        assert gone[0] not in _timestamp_keys(svc)
        assert len(_exclude_lines(svc)) == 3
        svc._record_auto_heal.assert_called_once()

    def test_file_that_reappears_is_kept_and_forgotten(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"], ["back.mkv"])

        svc.auto_heal_stale_entries(now=1000.0)
        (root / "back.mkv").write_text("x")  # e.g. a move finished
        svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        assert len(_exclude_lines(svc)) == 4
        assert svc._auto_heal_first_seen["exclude"] == {}


class TestSafetyRails:

    def test_off_unless_enabled(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        settings = json.loads(svc.settings_file.read_text())
        del settings["auto_heal_tracking"]
        svc.settings_file.write_text(json.dumps(settings))
        _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"], ["gone.mkv"])

        svc.auto_heal_stale_entries(now=1000.0)
        svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        assert len(_exclude_lines(svc)) == 4

    def test_running_operation_resets_the_clock(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"], ["gone.mkv"])

        svc.auto_heal_stale_entries(now=1000.0)
        idle_runners.is_running = True
        svc.auto_heal_stale_entries(now=1000.0 + GRACE)
        idle_runners.is_running = False
        # Grace starts over after the run; one more cycle is not enough.
        svc.auto_heal_stale_entries(now=1000.0 + GRACE + 300)

        assert len(_exclude_lines(svc)) == 4

    def test_missing_cache_dir_is_a_no_op(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv"], ["gone.mkv"])
        svc.auto_heal_stale_entries(now=1000.0)
        for f in root.iterdir():
            f.unlink()
        root.rmdir()  # pool unmounted

        svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        assert len(_exclude_lines(svc)) == 2

    def test_mass_disappearance_is_left_alone(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        present = [f"keep{i}.mkv" for i in range(10)]
        gone = [f"gone{i}.mkv" for i in range(30)]
        _populate(svc, root, present, gone)

        svc.auto_heal_stale_entries(now=1000.0)
        removed = svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        assert removed == {"exclude": 0, "timestamps": 0}
        assert len(_exclude_lines(svc)) == 40

    def test_pinned_and_released_paths_are_never_removed(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        gone = _populate(svc, root, ["a.mkv", "b.mkv", "c.mkv"],
                         ["pinned.mkv", "released.mkv", "gone.mkv"])
        svc._get_pinned_cache_paths.return_value = {gone[0]}
        svc.get_released_files.return_value = {gone[1]}

        svc.auto_heal_stale_entries(now=1000.0)
        svc.auto_heal_stale_entries(now=1000.0 + GRACE)

        lines = _exclude_lines(svc)
        assert gone[0] in lines and gone[1] in lines
        assert gone[2] not in lines


class TestOnlyFilesReallyGone:
    """Missing from the cache scan is not the same as gone from the cache."""

    def _add_mapping(self, svc, tmp_path, name, **extra):
        root = tmp_path / "cache" / name
        real = tmp_path / "user" / name
        root.mkdir(parents=True)
        real.mkdir(parents=True)
        settings = json.loads(svc.settings_file.read_text())
        settings["path_mappings"].append({
            "name": name, "cache_path": str(root), "real_path": str(real),
            "cacheable": True, "enabled": True, **extra})
        svc.settings_file.write_text(json.dumps(settings))
        svc._settings_mtime = None
        return root

    def _track(self, svc, *paths):
        with open(svc.exclude_file, "a", encoding="utf-8") as f:
            f.writelines(f"{p}\n" for p in paths)
        data = json.loads(svc.timestamps_file.read_text())
        data.update({str(p): {"cached_at": "2026-11-01T00:00:00"} for p in paths})
        svc.timestamps_file.write_text(json.dumps(data))

    def _assert_only_removed(self, svc, gone, kept):
        svc.auto_heal_stale_entries(now=1000.0)
        assert svc.auto_heal_stale_entries(now=1000.0 + GRACE) == {
            "exclude": 1, "timestamps": 1}
        for tracked in (_exclude_lines(svc), _timestamp_keys(svc)):
            assert gone not in tracked
            assert {str(p) for p in kept} <= set(tracked)

    @pytest.mark.parametrize("flag", ["enabled", "cacheable"])
    @pytest.mark.parametrize("parent", ["", "Movies/"])
    def test_disabled_mapping_is_kept(self, tmp_path, idle_runners, flag, parent):
        svc, root = _make_service(tmp_path)
        gone, = _populate(svc, root, ["a.mkv", "b.mkv"], ["gone.mkv"])
        tv = self._add_mapping(svc, tmp_path, parent + "TV", **{flag: False})
        (tv / "here.mkv").write_text("x")
        self._track(svc, tv / "here.mkv", tv / "missing.mkv")

        self._assert_only_removed(svc, gone, [tv / "here.mkv", tv / "missing.mkv"])

    @pytest.mark.parametrize("leftover_dir", [False, True])
    def test_empty_cache_folder_is_kept(self, tmp_path, idle_runners, leftover_dir):
        svc, root = _make_service(tmp_path)
        gone, = _populate(svc, root, ["a.mkv", "b.mkv"], ["gone.mkv"])
        tv = self._add_mapping(svc, tmp_path, "TV")  # second pool, unmounted
        if leftover_dir:
            (tv / "Show").mkdir()
        self._track(svc, tv / "Show" / "e1.mkv", tv / "Show" / "e2.mkv")

        self._assert_only_removed(
            svc, gone, [tv / "Show" / "e1.mkv", tv / "Show" / "e2.mkv"])

    def test_existing_file_the_scan_skips_is_kept(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path, {"excluded_folders": ["Extras"]})
        gone, = _populate(svc, root, ["a.mkv", "b.mkv"], ["gone.mkv"])
        (root / "Extras").mkdir()
        (root / "Extras" / "here.mkv").write_text("x")
        self._track(svc, root / "Extras" / "here.mkv")

        self._assert_only_removed(svc, gone, [root / "Extras" / "here.mkv"])

    def test_unreadable_path_is_kept(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        gone, bad = _populate(svc, root, ["a.mkv", "b.mkv"], ["gone.mkv", "bad.mkv"])
        import os
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if str(path) == bad:
                raise OSError(5, "Input/output error")
            return real_stat(path, *args, **kwargs)

        with patch("web.services.maintenance_service.os.stat", side_effect=stat):
            self._assert_only_removed(svc, gone, [bad])


class TestPendingUpgrades:
    """Upgrade detection reads the old entries, so they must outlive the grace
    period while the OnDeck tracker still has the old file's rating_key."""

    def _heal_after_grace(self, svc):
        svc.auto_heal_stale_entries(now=1000.0)
        return svc.auto_heal_stale_entries(now=1000.0 + GRACE)

    def _track_ondeck(self, svc, real_path, **entry):
        svc.test_cache_service.ondeck_file.write_text(json.dumps({real_path: entry}))

    @pytest.mark.parametrize("auto_transfer", [True, False])
    def test_kept_while_ondeck_tracker_has_the_rating_key(
            self, tmp_path, idle_runners, auto_transfer):
        svc, root = _make_service(tmp_path, {"auto_transfer_upgrades": auto_transfer})
        old, gone = _populate(svc, root, ["a.mkv", "b.mkv"], ["old.mkv", "gone.mkv"])
        self._track_ondeck(svc, str(tmp_path / "user" / "Movies" / "old.mkv"), rating_key="42")

        assert self._heal_after_grace(svc) == {"exclude": 1, "timestamps": 1}
        assert old in _exclude_lines(svc) and old in _timestamp_keys(svc)
        assert gone not in _exclude_lines(svc)

        # The run dropped the tracker entry: nothing can transfer it any more.
        svc.test_cache_service.ondeck_file.write_text("{}")
        assert self._heal_after_grace(svc) == {"exclude": 1, "timestamps": 1}

    def test_removed_when_tracker_entry_has_no_rating_key(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv", "b.mkv"], ["old.mkv"])
        self._track_ondeck(svc, str(tmp_path / "user" / "Movies" / "old.mkv"), users=["u"])
        assert self._heal_after_grace(svc)["exclude"] == 1

    def test_unreadable_tracker_skips_the_cycle(self, tmp_path, idle_runners):
        svc, root = _make_service(tmp_path)
        _populate(svc, root, ["a.mkv", "b.mkv"], ["old.mkv"])
        svc.test_cache_service.ondeck_file.write_text("{broken")
        assert self._heal_after_grace(svc) == {"exclude": 0, "timestamps": 0}

    def test_user_and_user0_paths_match(self, tmp_path):
        svc, _ = _make_service(tmp_path)
        cache_svc = svc.test_cache_service
        svc.settings_file.write_text(json.dumps({"path_mappings": [
            {"cache_path": "/mnt/cache/M", "real_path": "/mnt/user0/M", "enabled": True}]}))
        self._track_ondeck(svc, "/mnt/user/M/old.mkv", rating_key="42")
        assert cache_svc.get_possible_upgrades(
            {"/mnt/cache/M/old.mkv", "/mnt/cache/M/x.mkv"}) == {"/mnt/cache/M/old.mkv"}


class TestRemoveExcludeEntries:

    def test_keeps_unrelated_lines_verbatim_and_in_order(self, tmp_path):
        svc, root = _make_service(tmp_path)
        svc.exclude_file.write_text(
            f"{root}/b.mkv\n\n{root}/gone.mkv\n{root}/a.mkv\n", encoding="utf-8")

        assert svc._remove_exclude_entries({f"{root}/gone.mkv"}) == 1
        assert svc.exclude_file.read_text() == f"{root}/b.mkv\n\n{root}/a.mkv\n"


class TestWebCacheHook:

    def test_pre_refresh_hook_runs_before_callbacks(self, tmp_path):
        from web.services.web_cache import WebCacheService
        with patch("web.services.web_cache.DATA_DIR", tmp_path):
            cache = WebCacheService()
        cache._disk_cache_file = tmp_path / "web_ui_cache.json"
        order = []
        cache.register_pre_refresh_hook(lambda: order.append("hook"))
        cache.register_refresh_callback("k", lambda: order.append("refresh") or {})
        cache.refresh_all()
        assert order == ["hook", "refresh"]

    def test_failing_hook_does_not_block_refresh(self, tmp_path):
        from web.services.web_cache import WebCacheService
        with patch("web.services.web_cache.DATA_DIR", tmp_path):
            cache = WebCacheService()
        cache._disk_cache_file = tmp_path / "web_ui_cache.json"
        ran = []

        def boom():
            raise RuntimeError("nope")
        cache.register_pre_refresh_hook(boom)
        cache.register_refresh_callback("k", lambda: ran.append(1) or {})
        cache.refresh_all()
        assert ran == [1]
