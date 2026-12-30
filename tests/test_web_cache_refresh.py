"""
Background refresh of the dashboard numbers (#270).

One audit per refresh, every 5 minutes while the web UI is in use and hourly
otherwise. Older numbers are shown while fresh ones are computed.
"""

import json
import sys
import threading
import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

for _mod in ("fcntl", "pwd", "grp"):
    sys.modules.setdefault(_mod, types.ModuleType(_mod))


def _force_real_modules():
    """Several test modules park a MagicMock in sys.modules['web.config']; drop those."""
    for name in list(sys.modules):
        if (name == "web" or name.startswith("web.")) and isinstance(sys.modules[name], MagicMock):
            del sys.modules[name]
    import web.config  # noqa: F401
    import web.main  # noqa: F401


_force_real_modules()

from fastapi.testclient import TestClient  # noqa: E402

import web.main as main  # noqa: E402
import web.routers.maintenance as maintenance_router  # noqa: E402
import web.services as services  # noqa: E402
import web.services.maintenance_service as maintenance_mod  # noqa: E402
import web.services.web_cache as wc  # noqa: E402

KEY = wc.CACHE_KEY_DASHBOARD_STATS


class Clock:
    def __init__(self):
        self.now = 10_000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock():
    fake = Clock()
    with patch.object(wc.time, "monotonic", fake.monotonic):
        yield fake


@pytest.fixture
def cache(tmp_path):
    """A real WebCacheService on a temp folder, installed as the singleton."""
    with patch.object(wc, "DATA_DIR", tmp_path):
        service = wc.WebCacheService()
    with patch.object(wc, "_web_cache_service", service):
        yield service
        service.stop_background_refresh()


@pytest.fixture
def audits():
    """Count run_full_audit() calls behind a real MaintenanceService."""
    calls = []

    def fake_audit(self):
        calls.append(1)
        return maintenance_mod.AuditResults(
            cache_file_count=0, exclude_entry_count=0, timestamp_entry_count=0)

    fakes = {name: MagicMock() for name in
             ("get_cache_service", "get_settings_service", "get_operation_runner", "get_scheduler_service")}
    fakes["get_operation_runner"].return_value.is_running = False
    maintenance = object.__new__(maintenance_mod.MaintenanceService)
    with patch.object(maintenance_mod.MaintenanceService, "run_full_audit", fake_audit), \
         patch.object(wc.WebCacheService, "_save_to_disk"), \
         patch.object(services, "get_maintenance_service", lambda: maintenance), \
         patch.object(maintenance_router, "get_maintenance_service", lambda: maintenance), \
         patch.multiple(services, **fakes):
        yield calls


def _put(cache, age_seconds, **extra):
    data = {"health_duplicate_count": 0, "marker": "old", **extra}
    cache._cache[KEY] = wc.CacheEntry(data=data, updated_at=datetime.now() - timedelta(seconds=age_seconds))


def _wait(cache):
    cache._on_demand_thread.join(timeout=5)
    assert not cache._on_demand_thread.is_alive()


class TestOneAudit:
    def test_background_refresh_audits_once(self, cache, audits):
        _put(cache, 10)
        with patch.object(wc.WebCacheService, "start_background_refresh"):
            wc.init_web_cache()
        cache.refresh_all()
        assert len(audits) == 1

    def test_maintenance_page_audits_once(self, cache, audits):
        with patch.dict(maintenance_router._audit_results_cache, {"results": None, "updated_at": None}):
            maintenance_router._get_cached_audit_results()
        assert len(audits) == 1

    def test_startup_without_numbers_audits_once(self, cache, audits):
        with patch.object(wc.WebCacheService, "start_background_refresh"):
            wc.init_web_cache()
        _wait(cache)
        assert len(audits) == 1
        assert cache.get(KEY) is not None

    def test_entries_of_earlier_versions_are_dropped(self, tmp_path):
        entry = {"data": {"a": 1}, "updated_at": datetime.now().isoformat()}
        (tmp_path / "web_ui_cache.json").write_text(json.dumps(
            {KEY: entry, "maintenance_audit": entry, "maintenance_health": entry}))
        with patch.object(wc, "DATA_DIR", tmp_path):
            assert set(wc.WebCacheService()._cache) == {KEY}


class TestInterval:
    def test_hourly_when_nobody_uses_the_ui(self, cache, clock):
        cache._last_refresh = clock.now
        assert cache.seconds_until_refresh() == 3600

    def test_five_minutes_while_the_ui_is_used(self, cache, clock):
        cache._last_refresh = clock.now
        cache.note_ui_activity()
        assert cache.seconds_until_refresh() == 300

    def test_back_to_hourly_once_the_ui_is_closed(self, cache, clock):
        cache.note_ui_activity()
        cache._last_refresh = clock.now
        clock.now += 299
        assert cache.is_ui_active()
        clock.now += 1
        assert not cache.is_ui_active()
        assert cache.seconds_until_refresh() == 3300

    def test_due_at_once_when_the_ui_opens_after_a_quiet_spell(self, cache, clock):
        cache._last_refresh = clock.now
        clock.now += 1200
        assert cache.seconds_until_refresh() == 2400
        cache.note_ui_activity()
        assert cache.seconds_until_refresh() == 0

    def test_fresh_numbers_push_the_next_refresh_back(self, cache, clock):
        cache.register_refresh_callback(KEY, dict)
        cache._last_refresh = clock.now - 3000
        cache.set(KEY, {}, save_to_disk=False)
        assert cache.seconds_until_refresh() == 3600

    def _run_loop(self, cache, clock, hours, active=False, fail=False):
        """Drive the real loop on the fake clock; returns the refresh times."""
        start, refreshed = clock.now, []

        def wait(timeout):
            clock.now += timeout
            if active:
                cache.note_ui_activity()
            return clock.now - start > hours * 3600

        def callback():
            refreshed.append(clock.now - start)
            if fail:
                raise RuntimeError("no numbers")
            return {}

        cache.register_refresh_callback(KEY, callback)
        cache._last_refresh = clock.now
        with patch.object(cache._stop_refresh, "wait", wait), patch.object(cache, "_save_to_disk"):
            cache.start_background_refresh()
            cache._refresh_thread.join(timeout=5)
            assert not cache._refresh_thread.is_alive()
        return refreshed

    def test_loop_runs_hourly_when_idle(self, cache, clock):
        assert self._run_loop(cache, clock, hours=3) == [3600, 7200, 10800]

    def test_loop_runs_every_five_minutes_when_active(self, cache, clock):
        assert self._run_loop(cache, clock, hours=0.5, active=True) == [300, 600, 900, 1200, 1500, 1800]

    def test_a_failing_refresh_keeps_the_interval(self, cache, clock):
        assert self._run_loop(cache, clock, hours=2, fail=True) == [3600, 7200]

    def test_a_restart_does_not_stretch_the_interval(self, cache, clock):
        cache.register_refresh_callback(KEY, dict)
        _put(cache, 3000)
        with patch.object(cache._stop_refresh, "wait", lambda timeout: True):
            cache.start_background_refresh()
        assert cache.seconds_until_refresh() == pytest.approx(600, abs=5)


class TestOlderNumbers:
    @pytest.fixture(autouse=True)
    def _runner(self):
        with patch.object(services, "get_operation_runner", return_value=MagicMock(is_running=False)), \
             patch.object(wc.WebCacheService, "_save_to_disk"):
            yield

    def test_fresh_numbers_start_no_refresh(self, cache):
        _put(cache, 60)
        stats, age, refreshing = wc.get_dashboard_stats()
        assert (stats["marker"], age, refreshing) == ("old", "1 min ago", False)
        assert cache._on_demand_thread is None

    def test_older_numbers_are_returned_while_refreshing(self, cache):
        release, calls = threading.Event(), []

        def compute():
            calls.append(1)
            release.wait(5)
            return {"health_duplicate_count": 0, "marker": "new"}

        cache.register_refresh_callback(KEY, compute)
        _put(cache, 2400)
        for _ in range(3):
            stats, age, refreshing = wc.get_dashboard_stats()
            assert (stats["marker"], age, refreshing) == ("old", "40 min ago", True)
        release.set()
        _wait(cache)
        stats, age, refreshing = wc.get_dashboard_stats()
        assert (stats["marker"], age, refreshing) == ("new", "just now", False)
        assert len(calls) == 1

    def test_a_failed_refresh_is_not_retried_right_away(self, cache, clock):
        calls = []

        def fail():
            calls.append(1)
            raise RuntimeError("no numbers")

        cache.register_refresh_callback(KEY, fail)
        _put(cache, 2400)
        wc.get_dashboard_stats()
        _wait(cache)
        assert wc.get_dashboard_stats()[2] is False
        assert len(calls) == 1
        clock.now += cache.ON_DEMAND_RETRY_SECONDS
        wc.get_dashboard_stats()
        _wait(cache)
        assert len(calls) == 2

    def test_two_requests_without_numbers_compute_once(self, cache):
        started, release, calls, results = threading.Event(), threading.Event(), [], []

        def compute():
            calls.append(1)
            started.set()
            release.wait(5)
            return {"health_duplicate_count": 0, "marker": "new"}

        with patch.object(wc, "_compute_dashboard_stats", compute):
            threads = [threading.Thread(target=lambda: results.append(wc.get_dashboard_stats()))
                       for _ in range(2)]
            for t in threads:
                t.start()
            assert started.wait(5)
            release.set()
            for t in threads:
                t.join(5)
        assert len(calls) == 1
        assert [r[0]["marker"] for r in results] == ["new", "new"]


class TestRequests:
    @pytest.fixture
    def client(self, cache):
        auth = MagicMock()
        auth.is_auth_enabled.return_value = False
        with patch("web.services.auth_service.get_auth_service", return_value=auth), \
             patch.object(main.setup, "is_setup_complete", return_value=True), \
             patch.object(services, "get_operation_runner", return_value=MagicMock(is_running=False)):
            yield TestClient(main.app)

    @pytest.mark.parametrize("path, headers, counts", [
        ("/api/health", {"Accept": "*/*"}, False),
        ("/api/health", {"Accept": "*/*", "X-Api-Key": "k"}, False),
        ("/static/css/custom.css", {"Accept": "text/css,*/*"}, False),
        ("/api/health", {"Accept": "*/*", "HX-Request": "true"}, True),
        ("/api/health", {"Accept": "text/html,application/xhtml+xml"}, True),
    ])
    def test_only_ui_requests_count_as_activity(self, client, cache, path, headers, counts):
        client.get(path, headers=headers)
        assert cache.is_ui_active() is counts

    def test_container_polls_until_fresh_numbers_are_in(self, client, cache):
        release = threading.Event()
        new = {**STATS, "cache_files": 4242}

        def compute():
            release.wait(5)
            return new

        cache.register_refresh_callback(KEY, compute)
        _put(cache, 2400, **STATS)
        with patch.object(wc.WebCacheService, "_save_to_disk"):
            first = client.get("/api/dashboard/stats-content")
            assert "40 min ago, refreshing" in first.text
            assert "stats-content?waiting=true" in first.text

            waiting = client.get("/api/dashboard/stats-content?waiting=true")
            assert (waiting.status_code, waiting.text) == (204, "")

            release.set()
            _wait(cache)
            done = client.get("/api/dashboard/stats-content?waiting=true")
        assert done.status_code == 200
        assert "4242" in done.text and "just now" in done.text
        assert "waiting=true" not in done.text


STATS = {
    "cache_files": 1, "cache_size": "1.00 GB", "cache_limit": "10.00 GB", "usage_percent": 10,
    "cached_files_size": "1.00 GB", "associated_files_count": 0, "ondeck_count": 0,
    "ondeck_tracked_count": 0, "watchlist_count": 0, "watchlist_tracked_count": 0,
    "last_run": "Never", "is_running": False, "plex_connected": True, "schedule_enabled": False,
    "next_run": "Not scheduled", "next_run_relative": None, "health_status": "healthy",
    "health_issues": 0, "health_warnings": 0, "health_orphaned_count": 0,
    "health_stale_exclude_count": 0, "health_stale_timestamp_count": 0, "health_duplicate_count": 0,
    "health_duplicate_orphan_count": 0, "health_duplicate_orphan_bytes": None, "last_run_summary": None,
    "eviction_over_threshold": False, "eviction_over_by_display": None, "cache_limit_exceeded": False,
    "cache_limit_approaching": False, "configured_limit_display": None, "configured_limit_percent": 0,
    "eviction_threshold_display": None, "min_free_space_warning": False,
}
