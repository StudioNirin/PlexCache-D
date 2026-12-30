"""Web cache service - manages in-memory and disk caching for web UI performance"""

import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)

from web.config import PROJECT_ROOT, DATA_DIR
from core.system_utils import format_bytes, format_duration, format_cache_age


@dataclass
class CacheEntry:
    """A cached data entry with timestamp"""
    data: Any
    updated_at: datetime

    def age_seconds(self) -> float:
        """Get age of cache entry in seconds"""
        return (datetime.now() - self.updated_at).total_seconds()

    def is_stale(self, max_age_seconds: int) -> bool:
        """Check if cache entry is older than max_age_seconds"""
        return self.age_seconds() > max_age_seconds


class WebCacheService:
    """
    Manages caching for expensive operations like file scanning.

    Features:
    - In-memory cache with TTL
    - Disk persistence for instant startup
    - Background refresh task
    - Thread-safe operations
    """

    # Default TTL of 5 minutes
    DEFAULT_TTL_SECONDS = 300

    # Background refresh interval while the web UI is open (5 minutes)
    REFRESH_INTERVAL_SECONDS = 300

    # Background refresh interval while nobody is using the web UI (1 hour).
    # Never "off": the audit also moves tracking to files Sonarr/Radarr replaced,
    # which keeps the Unraid mover away from them.
    IDLE_REFRESH_INTERVAL_SECONDS = 3600

    # How long after its last request the web UI still counts as open. Open
    # pages poll every few seconds (about once a minute in a hidden tab).
    UI_ACTIVE_WINDOW_SECONDS = 300

    # Wait this long before an on-demand refresh is tried again
    ON_DEMAND_RETRY_SECONDS = 60

    def __init__(self):
        self._cache: Dict[str, CacheEntry] = {}
        self._lock = threading.RLock()
        self._refresh_thread: Optional[threading.Thread] = None
        self._stop_refresh = threading.Event()
        self._refresh_callbacks: Dict[str, Callable] = {}
        # Held while data is being computed, so two callers never audit at once
        self.compute_lock = threading.Lock()
        self._on_demand_thread: Optional[threading.Thread] = None
        self._on_demand_started: Optional[float] = None
        self._last_ui_activity: Optional[float] = None
        self._last_refresh = time.monotonic()
        self._disk_cache_file = DATA_DIR / "web_ui_cache.json"

        # Load from disk on init
        self._load_from_disk()

    def get(self, key: str, max_age_seconds: Optional[int] = None) -> Optional[Any]:
        """
        Get cached data if available and not stale.

        Args:
            key: Cache key
            max_age_seconds: Max age in seconds (None = use default TTL)

        Returns:
            Cached data or None if not available/stale
        """
        if max_age_seconds is None:
            max_age_seconds = self.DEFAULT_TTL_SECONDS

        with self._lock:
            entry = self._cache.get(key)
            if entry and not entry.is_stale(max_age_seconds):
                return entry.data
        return None

    def get_with_age(self, key: str) -> tuple:
        """
        Get cached data along with its age, regardless of staleness.

        Returns:
            (data, updated_at) or (None, None) if not cached
        """
        with self._lock:
            entry = self._cache.get(key)
            if entry:
                return entry.data, entry.updated_at
        return None, None

    def set(self, key: str, data: Any, save_to_disk: bool = True):
        """
        Store data in cache.

        Args:
            key: Cache key
            data: Data to cache
            save_to_disk: Whether to persist to disk
        """
        with self._lock:
            self._cache[key] = CacheEntry(data=data, updated_at=datetime.now())
            if key in self._refresh_callbacks:
                self._last_refresh = time.monotonic()

        if save_to_disk:
            self._save_to_disk()

    def invalidate(self, key: str):
        """Remove a specific cache entry"""
        with self._lock:
            if key in self._cache:
                del self._cache[key]

    def invalidate_all(self):
        """Clear all cache entries"""
        with self._lock:
            self._cache.clear()

    def get_last_updated(self, key: str) -> Optional[datetime]:
        """Get the timestamp when a cache entry was last updated"""
        with self._lock:
            entry = self._cache.get(key)
            return entry.updated_at if entry else None

    def register_refresh_callback(self, key: str, callback: Callable):
        """
        Register a callback function to refresh a specific cache key.

        Args:
            key: Cache key
            callback: Function that returns the fresh data
        """
        self._refresh_callbacks[key] = callback

    def refresh(self, key: str) -> Any:
        """
        Force refresh a specific cache key using its registered callback.

        Returns:
            Fresh data or None if no callback registered
        """
        callback = self._refresh_callbacks.get(key)
        if callback:
            try:
                data = callback()
                self.set(key, data)
                return data
            except Exception as e:
                logger.error("Error refreshing '%s': %s", key, e)
        return None

    def refresh_all(self):
        """Refresh all registered cache keys.

        Logs a WARNING if a single refresh cycle exceeds ``REFRESH_INTERVAL_SECONDS``
        — that means the background thread cannot keep up with its own interval
        (e.g. a very large library pushing ``run_full_audit`` past 5 minutes) and
        dashboard data will stall until the cycle finishes. See
        https://github.com/StudioNirin/PlexCache-R/issues/136.
        """
        start = time.monotonic()
        with self.compute_lock:
            for key in self._refresh_callbacks:
                self.refresh(key)
        elapsed = time.monotonic() - start
        if elapsed > self.REFRESH_INTERVAL_SECONDS:
            logger.warning(
                "Background refresh cycle took %.1fs — longer than the %ds "
                "refresh interval. Dashboard data may be stale; consider "
                "auditing path_mappings / cache_path values.",
                elapsed, self.REFRESH_INTERVAL_SECONDS,
            )

    def refresh_in_background(self, key: str) -> bool:
        """Refresh one key in a background thread, unless that is already happening.

        Returns:
            True while a refresh is running, False if none is (the last one ended
            less than ``ON_DEMAND_RETRY_SECONDS`` ago without fresh data).
        """
        with self._lock:
            if self._on_demand_thread and self._on_demand_thread.is_alive():
                return True

            now = time.monotonic()
            if (self._on_demand_started is not None
                    and now - self._on_demand_started < self.ON_DEMAND_RETRY_SECONDS):
                return False
            self._on_demand_started = now

            def run():
                with self.compute_lock:
                    # Someone else may have refreshed it while we waited
                    if self.get(key) is None:
                        self.refresh(key)

            self._on_demand_thread = threading.Thread(target=run, daemon=True, name="WebCacheOnDemand")
            self._on_demand_thread.start()
            return True

    def note_ui_activity(self):
        """Record that someone is using the web UI."""
        self._last_ui_activity = time.monotonic()

    def is_ui_active(self) -> bool:
        """Whether the web UI has been used recently."""
        last = self._last_ui_activity
        return last is not None and time.monotonic() - last < self.UI_ACTIVE_WINDOW_SECONDS

    def seconds_until_refresh(self) -> float:
        """Time left until the next background refresh is due (0 = due now)."""
        interval = self.REFRESH_INTERVAL_SECONDS if self.is_ui_active() else self.IDLE_REFRESH_INTERVAL_SECONDS
        return max(0.0, self._last_refresh + interval - time.monotonic())

    def start_background_refresh(self):
        """Start the background thread that refreshes all cached data.

        Runs every ``REFRESH_INTERVAL_SECONDS`` while the web UI is in use and every
        ``IDLE_REFRESH_INTERVAL_SECONDS`` otherwise.
        """
        if self._refresh_thread and self._refresh_thread.is_alive():
            return  # Already running

        self._stop_refresh.clear()

        # Count from the data loaded from disk, so restarts don't stretch the interval
        with self._lock:
            ages = [self._cache[key].age_seconds() for key in self._refresh_callbacks if key in self._cache]
        if ages:
            self._last_refresh = time.monotonic() - max(0.0, max(ages))

        def refresh_loop():
            # Always wait before the first refresh: startup has its own (init_web_cache)
            wait = self.REFRESH_INTERVAL_SECONDS
            while not self._stop_refresh.wait(timeout=wait):
                if self.seconds_until_refresh() <= 0:
                    logger.info("Background refresh triggered at %s", datetime.now().strftime('%H:%M:%S'))
                    self.refresh_all()
                    # Counts from the attempt, so a failing refresh isn't retried in a loop
                    self._last_refresh = time.monotonic()
                # Wake at least every 5 minutes to notice that the UI was opened
                wait = max(1.0, min(self.REFRESH_INTERVAL_SECONDS, self.seconds_until_refresh()))

        self._refresh_thread = threading.Thread(target=refresh_loop, daemon=True, name="WebCacheRefresh")
        self._refresh_thread.start()
        logger.info(
            "Background refresh started (every %ds while the web UI is in use, every %ds otherwise)",
            self.REFRESH_INTERVAL_SECONDS, self.IDLE_REFRESH_INTERVAL_SECONDS,
        )

    def stop_background_refresh(self):
        """Stop the background refresh thread"""
        self._stop_refresh.set()
        if self._refresh_thread:
            self._refresh_thread.join(timeout=5)

    def _load_from_disk(self):
        """Load cached data from disk"""
        if not self._disk_cache_file.exists():
            return

        try:
            with open(self._disk_cache_file, 'r', encoding='utf-8') as f:
                disk_data = json.load(f)

            with self._lock:
                for key, entry_data in disk_data.items():
                    if key in _RETIRED_CACHE_KEYS:
                        continue
                    # Parse the stored datetime
                    updated_at = datetime.fromisoformat(entry_data['updated_at'])
                    self._cache[key] = CacheEntry(
                        data=entry_data['data'],
                        updated_at=updated_at
                    )
            logger.info("Loaded %d entries from disk cache", len(disk_data))
        except (json.JSONDecodeError, IOError, KeyError) as e:
            logger.warning("Could not load disk cache: %s", e)

    def _save_to_disk(self):
        """Save current cache to disk"""
        try:
            # Ensure data directory exists
            self._disk_cache_file.parent.mkdir(parents=True, exist_ok=True)

            with self._lock:
                disk_data = {}
                for key, entry in self._cache.items():
                    # Only save serializable data
                    try:
                        disk_data[key] = {
                            'data': entry.data,
                            'updated_at': entry.updated_at.isoformat()
                        }
                    except (TypeError, ValueError):
                        # Skip non-serializable entries
                        pass

            with open(self._disk_cache_file, 'w', encoding='utf-8') as f:
                json.dump(disk_data, f, indent=2, default=str)

        except IOError as e:
            logger.warning("Could not save disk cache: %s", e)


# Cache keys
CACHE_KEY_DASHBOARD_STATS = "dashboard_stats"

# Written to disk by earlier versions, no longer used
_RETIRED_CACHE_KEYS = {"maintenance_audit", "maintenance_health"}


def _compute_dashboard_stats() -> dict:
    """Build a fresh dashboard-stats dict from the service layer."""
    # Imports deferred to avoid circular dependencies at module import time.
    from core.activity import load_last_run_summary
    from web.services import (
        get_cache_service,
        get_settings_service,
        get_operation_runner,
        get_scheduler_service,
        get_maintenance_service,
    )

    cache_service = get_cache_service()
    settings_service = get_settings_service()
    operation_runner = get_operation_runner()
    scheduler_service = get_scheduler_service()
    maintenance_service = get_maintenance_service()

    cache_stats = cache_service.get_cache_stats()
    plex_connected = settings_service.check_plex_connection()
    last_run = settings_service.get_last_run_time() or "Never"
    schedule_status = scheduler_service.get_status()
    health = maintenance_service.get_health_summary()

    stats = {
        "cache_files": cache_stats["cache_files"],
        "cache_size": cache_stats["cache_size"],
        "cache_limit": cache_stats["cache_limit"],
        "usage_percent": cache_stats["usage_percent"],
        "cached_files_size": cache_stats.get("cached_files_size"),
        "associated_files_count": cache_stats.get("associated_files_count", 0),
        "ondeck_count": cache_stats["ondeck_count"],
        "ondeck_tracked_count": cache_stats.get("ondeck_tracked_count", 0),
        "watchlist_count": cache_stats["watchlist_count"],
        "watchlist_tracked_count": cache_stats.get("watchlist_tracked_count", 0),
        "eviction_over_threshold": cache_stats.get("eviction_over_threshold", False),
        "eviction_over_by_display": cache_stats.get("eviction_over_by_display"),
        "cache_limit_exceeded": cache_stats.get("cache_limit_exceeded", False),
        "cache_limit_approaching": cache_stats.get("cache_limit_approaching", False),
        "configured_limit_display": cache_stats.get("configured_limit_display"),
        "configured_limit_percent": cache_stats.get("configured_limit_percent", 0),
        "eviction_threshold_display": cache_stats.get("eviction_threshold_display"),
        "min_free_space_warning": cache_stats.get("min_free_space_warning", False),
        "last_run": last_run,
        "is_running": operation_runner.is_running,
        "plex_connected": plex_connected,
        "schedule_enabled": schedule_status.get("enabled", False),
        "next_run": schedule_status.get("next_run_display", "Not scheduled"),
        "next_run_relative": schedule_status.get("next_run_relative"),
        "health_status": health["status"],
        "health_issues": health["orphaned_count"],
        "health_warnings": health["stale_exclude_count"] + health["stale_timestamp_count"] + health["duplicate_orphan_count"],
        "health_orphaned_count": health["orphaned_count"],
        "health_stale_exclude_count": health["stale_exclude_count"],
        "health_stale_timestamp_count": health["stale_timestamp_count"],
        "health_duplicate_count": health["duplicate_count"],
        "health_duplicate_orphan_count": health["duplicate_orphan_count"],
        "health_duplicate_orphan_bytes": health["duplicate_orphan_bytes_display"],
        "last_run_summary": None,
    }

    summary = load_last_run_summary()
    if summary:
        stats["last_run_summary"] = {
            "status": summary.get("status", "unknown"),
            "bytes_cached_display": format_bytes(summary["bytes_cached"]) if summary.get("bytes_cached") else "",
            "bytes_restored_display": format_bytes(summary["bytes_restored"]) if summary.get("bytes_restored") else "",
            "duration_display": format_duration(summary.get("duration_seconds", 0)),
            "error_count": summary.get("error_count", 0),
            "dry_run": summary.get("dry_run", False),
        }

    return stats


def _compute_and_store_dashboard_stats() -> dict:
    stats = _compute_dashboard_stats()
    get_web_cache_service().set(CACHE_KEY_DASHBOARD_STATS, stats)
    return stats


def get_dashboard_stats(use_cache: bool = True) -> tuple:
    """Return (stats_dict, cache_age_display, refreshing).

    With use_cache, older numbers are returned right away and ``refreshing`` is True
    while fresh ones are being computed in the background. Numbers are computed on
    the spot when there are none, or when they lack recent fields.
    """
    web_cache = get_web_cache_service()

    if not use_cache:
        with web_cache.compute_lock:
            return _compute_and_store_dashboard_stats(), "just now", False

    def cached():
        data, updated_at = web_cache.get_with_age(CACHE_KEY_DASHBOARD_STATS)
        # Stale cache from older fieldset: recompute fresh
        return (data, updated_at) if data and "health_duplicate_count" in data else (None, None)

    stats, updated_at = cached()
    if stats is None:
        with web_cache.compute_lock:
            # Another request may have computed them while we waited
            stats, updated_at = cached()
            if stats is None:
                return _compute_and_store_dashboard_stats(), "just now", False

    refreshing = False
    if web_cache.get(CACHE_KEY_DASHBOARD_STATS) is None:
        refreshing = web_cache.refresh_in_background(CACHE_KEY_DASHBOARD_STATS)

    # Override non-cacheable live flag
    from web.services import get_operation_runner
    stats["is_running"] = get_operation_runner().is_running
    return stats, format_cache_age(updated_at), refreshing


# Singleton instance
_web_cache_service: Optional[WebCacheService] = None
_web_cache_service_lock = threading.Lock()


def get_web_cache_service() -> WebCacheService:
    """Get or create the web cache service singleton"""
    global _web_cache_service
    if _web_cache_service is None:
        with _web_cache_service_lock:
            if _web_cache_service is None:
                _web_cache_service = WebCacheService()
    return _web_cache_service


def init_web_cache():
    """
    Initialize the web cache service and start background refresh.
    Call this on application startup.
    """
    service = get_web_cache_service()

    service.register_refresh_callback(CACHE_KEY_DASHBOARD_STATS, _compute_dashboard_stats)

    # Do initial refresh in background if cache is empty or very stale (> 1 hour)
    if service.get(CACHE_KEY_DASHBOARD_STATS, max_age_seconds=3600) is None:
        logger.info("Initial refresh: %s", CACHE_KEY_DASHBOARD_STATS)
        service.refresh_in_background(CACHE_KEY_DASHBOARD_STATS)

    service.start_background_refresh()

    return service
