"""Maintenance service - cache audit and fix actions"""

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Any, Tuple

from web.config import DATA_DIR, CONFIG_DIR, SETTINGS_FILE
from core.system_utils import get_array_direct_path, format_bytes, translate_container_to_host_path, translate_host_to_container_path, remove_from_exclude_file, remove_from_timestamps_file, apply_file_ownership, create_dir_with_ownership, sweep_empty_folders
from core.file_operations import (PLEXCACHED_EXTENSION, VIDEO_EXTENSIONS, SUBTITLE_EXTENSIONS, MEDIA_EXTENSIONS,
                                  FileMover, get_media_identity, get_partial_cache_path, is_video_file,
                                  name_bytes, name_matches_video_stem, name_max)
from core.media_grouping import group_ordered, parse_show_episode


def _strip_plexcached(path: str) -> str:
    """Safely strip .plexcached suffix from a path.

    Returns the original path (with file extension intact).
    Raises ValueError if the result would have no file extension at all,
    which indicates a malformed .plexcached file (e.g., 'MovieName.plexcached'
    instead of 'MovieName.mkv.plexcached').
    """
    if not path.endswith(PLEXCACHED_EXTENSION):
        raise ValueError(f"Not a .plexcached file: {path}")
    original = path[:-len(PLEXCACHED_EXTENSION)]
    _, ext = os.path.splitext(original)
    if not ext:
        raise ValueError(
            f"Malformed .plexcached file (no file extension): {os.path.basename(path)}"
        )
    return original


@dataclass
class UntrackedFile:
    """A cache file not in the exclude list (at risk from Unraid mover)"""
    cache_path: str
    filename: str
    size: int
    size_display: str
    has_plexcached_backup: bool
    backup_path: Optional[str]
    has_array_duplicate: bool
    array_path: Optional[str]
    recommended_action: str  # "fix_with_backup", "sync_to_array", "add_to_exclude"
    created_at: Optional[datetime] = None
    age_days: float = 0.0
    has_invalid_timestamp: bool = False  # True if file has future date or very old date


@dataclass
class OrphanedBackup:
    """.plexcached file on array with no corresponding cache file or redundant backup"""
    plexcached_path: str
    original_filename: str
    size: int
    size_display: str
    restore_path: str
    backup_type: str = "orphaned"  # "orphaned", "redundant", "superseded", "malformed", or "repairable"
    # "orphaned" = no cache file AND no original on array (needs restore or delete)
    # "redundant" = no cache file BUT original exists on array (safe to delete)
    # "superseded" = old backup replaced by upgraded version on cache (safe to delete after review)
    # "malformed" = .plexcached without valid media extension (delete only — cannot restore)
    # "repairable" = malformed .plexcached with a media sibling (can be auto-repaired by adding extension)
    replacement_file: Optional[str] = None  # Path to the replacement file (for superseded backups)
    repair_path: Optional[str] = None  # Target path after repair (for repairable backups)


@dataclass
class ExtensionlessFile:
    """File without media extension found alongside its media counterpart.
    Likely created by a malformed .plexcached restore that stripped the extension."""
    file_path: str
    filename: str
    size: int
    size_display: str
    matching_media_file: str
    matching_media_path: str
    size_match: bool  # True if sizes match (strong indicator of exact duplicate)


@dataclass
class DuplicateFile:
    """File existing on both cache AND array"""
    cache_path: str
    array_path: str
    filename: str
    size: int
    size_display: str


@dataclass
class AuditResults:
    """Complete audit results"""
    cache_file_count: int
    exclude_entry_count: int
    timestamp_entry_count: int
    # Exclude entries whose file is actually on cache. The stat card renders
    # "N of M on cache", and exclude_entry_count includes stale lines for files
    # that are gone — which made N exceed M and render impossible values.
    excluded_on_cache_count: int = 0

    # Issues
    untracked_files: List[UntrackedFile] = field(default_factory=list)
    grouped_untracked: List[dict] = field(default_factory=list)  # Untracked videos with their sidecars
    # Files that belong to no untracked video: .nfo files and artwork beside
    # media PlexCache already manages, and the like. The page lists them after the
    # videos and only on request, since a library's worth of them buried the
    # new media the list is there to find (#252).
    other_untracked_groups: List[dict] = field(default_factory=list)
    other_untracked_count: int = 0
    other_untracked_size_display: str = ""
    other_untracked_types: List[str] = field(default_factory=list)  # e.g. [".nfo 30,950", ".jpg 50"]
    orphaned_plexcached: List[OrphanedBackup] = field(default_factory=list)
    extensionless_files: List[ExtensionlessFile] = field(default_factory=list)
    stale_exclude_entries: List[str] = field(default_factory=list)
    stale_timestamp_entries: List[str] = field(default_factory=list)
    duplicates: List[DuplicateFile] = field(default_factory=list)
    # Pinned cache files missing from the exclude list — would be eaten by the
    # Unraid mover on its next run. User declared these always-cached, so an
    # pinned file missing from the exclude list is a user-visible contract violation, not just
    # "untracked". Next run restores protection automatically.
    pinned_missing_from_exclude: List[str] = field(default_factory=list)

    # Health status
    health_status: str = "healthy"  # "healthy", "warnings", "critical"

    def calculate_health_status(self):
        """Calculate overall health status based on issues.

        Untracked files are informational (mover handles them naturally)
        and do NOT affect health status.
        """
        # Only truly orphaned backups are critical (not superseded or redundant)
        truly_orphaned = [b for b in self.orphaned_plexcached if b.backup_type == "orphaned"]
        # Critical: truly orphaned backups need immediate attention
        if truly_orphaned:
            self.health_status = "critical"
        # Warnings: stale entries need cleanup, superseded/redundant backups can be cleaned
        elif (self.stale_exclude_entries or self.stale_timestamp_entries
              or self.orphaned_plexcached or self.extensionless_files
              or self.pinned_missing_from_exclude):
            self.health_status = "warnings"
        else:
            self.health_status = "healthy"

    @property
    def total_issues(self) -> int:
        """Count of issues needing attention (excludes untracked files which are informational)"""
        return (len(self.orphaned_plexcached) +
                len(self.extensionless_files) +
                len(self.stale_exclude_entries) +
                len(self.stale_timestamp_entries) +
                len(self.pinned_missing_from_exclude))


@dataclass
class ActionResult:
    """Result of a fix action"""
    success: bool
    message: str
    affected_count: int = 0
    errors: List[str] = field(default_factory=list)
    affected_paths: List[str] = field(default_factory=list)


class _ByteProgressAggregator:
    """Thread-safe byte progress aggregator for parallel file operations.

    Collects per-chunk byte updates from multiple workers and reports
    aggregate (total_copied, total_bytes) to an external callback.
    """

    def __init__(self, total_bytes: int, external_callback: Optional[Callable]):
        self._lock = threading.Lock()
        self._total_bytes = total_bytes
        self._copied_bytes = 0
        self._external_callback = external_callback

    def make_worker_callback(self) -> Callable:
        """Create a per-worker callback that aggregates byte progress."""
        last_reported = [0]

        def callback(copied: int, file_size: int):
            delta = copied - last_reported[0]
            last_reported[0] = copied
            with self._lock:
                self._copied_bytes += delta
                if self._external_callback:
                    self._external_callback(self._copied_bytes, self._total_bytes)

        return callback


def _plex_session_files(plex: Any, session: Any) -> List[str]:
    """Files a Plex session is playing, from the session or, failing that, its item."""
    def files(item: Any) -> List[str]:
        return [part.file for media in (getattr(item, "media", None) or [])
                for part in (getattr(media, "parts", None) or []) if getattr(part, "file", None)]

    found = files(session)
    if found:
        return found
    rating_key = getattr(session, "ratingKey", None)
    return files(plex.fetchItem(int(rating_key))) if rating_key is not None else []


class MaintenanceService:
    """Service for cache auditing and maintenance actions"""

    # Auto-heal of stale tracking entries (see auto_heal_stale_entries).
    # Grace period: rides out a file that is briefly missing while Sonarr or
    # Radarr replaces it, short enough that the dashboard is clean again well
    # before the next run.
    AUTO_HEAL_GRACE_SECONDS = 30 * 60
    # Mass-disappearance brake: if more than this share of a tracking file
    # is stale at once (and more than AUTO_HEAL_GUARD_MIN entries), assume
    # a mount problem rather than real deletions and leave it alone.
    AUTO_HEAL_MAX_STALE_RATIO = 0.5
    AUTO_HEAL_GUARD_MIN = 20

    # Chunk size for copy progress reporting (4 MB)
    _COPY_CHUNK_SIZE = 4 * 1024 * 1024

    def __init__(self):
        # Use CONFIG_DIR and DATA_DIR for Docker compatibility
        self.settings_file = SETTINGS_FILE
        self.exclude_file = CONFIG_DIR / "plexcache_cached_files.txt"
        self.timestamps_file = DATA_DIR / "timestamps.json"
        self._cache_dirs: List[str] = []
        self._array_dirs: List[str] = []
        self._settings: Dict = {}
        self._settings_mtime: Optional[float] = None
        # Auto-heal: when each currently-stale entry was first seen stale
        # (time.monotonic()). An entry is only removed once it has stayed
        # stale for AUTO_HEAL_GRACE_SECONDS, see auto_heal_stale_entries().
        self._auto_heal_lock = threading.Lock()
        self._auto_heal_first_seen: Dict[str, Dict[str, float]] = {"exclude": {}, "timestamps": {}}

    def _load_settings(self) -> Dict:
        """Load settings from plexcache_settings.json.

        Reloads automatically when the file's modification time changes so this
        long-lived singleton never serves a stale snapshot. Previously the first
        load was memoized for the life of the web process; if settings were
        edited afterwards (e.g. path mappings gaining a cache_path) the audit
        kept scanning the old/empty cache path and flagged every tracked file as
        stale until a container restart. See StudioNirin/PlexCache-D#176.
        """
        try:
            mtime = self.settings_file.stat().st_mtime
        except OSError:
            # File missing or unreadable — keep serving the last good snapshot.
            return self._settings

        if self._settings and mtime == self._settings_mtime:
            return self._settings

        try:
            with open(self.settings_file, 'r', encoding='utf-8') as f:
                self._settings = json.load(f)
            self._settings_mtime = mtime
            # Settings changed on disk — paths derived in _get_paths() are stale.
            self._cache_dirs = []
            self._array_dirs = []
            return self._settings
        except (json.JSONDecodeError, IOError):
            return self._settings

    def _translate_host_to_container_path(self, path: str) -> str:
        """Translate host cache path to container path."""
        settings = self._load_settings()
        return translate_host_to_container_path(path, settings.get('path_mappings', []))

    def _translate_container_to_host_path(self, path: str) -> str:
        """Translate container cache path to host path for exclude file."""
        settings = self._load_settings()
        return translate_container_to_host_path(path, settings.get('path_mappings', []))

    def _get_pinned_cache_paths(self) -> Set[str]:
        """Return the current set of pinned cache-form paths.

        Used as a safety net in the cleanup actions so a transiently-missing
        pinned file is never dropped from the exclude list or timestamps.
        Failure returns an empty set — the cleanups fall back to their
        original (unfiltered) behavior rather than aborting.
        """
        try:
            from web.services import get_pinned_service
            return get_pinned_service().resolve_all_to_cache_paths()
        except Exception as e:
            logging.debug(f"MaintenanceService: could not resolve pinned paths: {e}")
            return set()

    def _should_skip_directory(self, dirname: str) -> bool:
        """Check if directory should be skipped during scanning.

        Always skips hidden directories (dot-prefixed like .Trash, .Recycle.Bin).
        Also skips user-configured excluded folders from settings.
        """
        # Always skip hidden directories (dot-prefixed)
        if dirname.startswith('.'):
            return True
        # Check user-configured excluded folders
        settings = self._load_settings()
        excluded = settings.get('excluded_folders', [])
        return dirname in excluded

    def _get_paths(self) -> tuple:
        """Get cache and array directory paths from settings"""
        # Load settings first: _load_settings() clears the cached dirs below when
        # the file changes, so this short-circuit can't return stale paths for
        # the life of the singleton (StudioNirin/PlexCache-D#176).
        settings = self._load_settings()
        if self._cache_dirs and self._array_dirs:
            return self._cache_dirs, self._array_dirs

        cache_dirs = []
        array_dirs = []

        path_mappings = settings.get('path_mappings', [])

        if path_mappings:
            for mapping in path_mappings:
                if not mapping.get('enabled', True):
                    continue

                cache_path = mapping.get('cache_path', '').rstrip('/\\') if mapping.get('cache_path') else ''
                real_path = mapping.get('real_path', '').rstrip('/\\')

                if mapping.get('cacheable', True) and cache_path and real_path:
                    # Convert real_path to array-direct path (ZFS-aware)
                    array_path = get_array_direct_path(real_path)
                    cache_dirs.append(cache_path)
                    array_dirs.append(array_path)
        else:
            # Legacy single-path mode
            cache_dir = settings.get('cache_dir', '').rstrip('/\\')
            real_source = settings.get('real_source', '').rstrip('/\\')
            nas_library_folders = settings.get('nas_library_folders', [])

            if cache_dir and real_source and nas_library_folders:
                array_source = get_array_direct_path(real_source)
                for folder in nas_library_folders:
                    folder = folder.strip('/\\')
                    cache_dirs.append(os.path.join(cache_dir, folder))
                    array_dirs.append(os.path.join(array_source, folder))

        self._cache_dirs = cache_dirs
        self._array_dirs = array_dirs
        return cache_dirs, array_dirs


    def _copy_with_progress(self, src: str, dst: str,
                             bytes_progress_callback: Optional[Callable] = None) -> None:
        """Copy file with chunked progress reporting, preserving metadata like shutil.copy2."""
        file_size = os.path.getsize(src)
        if bytes_progress_callback:
            bytes_progress_callback(0, file_size)

        copied = 0
        with open(src, 'rb') as fsrc, open(dst, 'wb') as fdst:
            while True:
                chunk = fsrc.read(self._COPY_CHUNK_SIZE)
                if not chunk:
                    break
                fdst.write(chunk)
                copied += len(chunk)
                if bytes_progress_callback:
                    bytes_progress_callback(copied, file_size)

        # Preserve file metadata (timestamps, permissions) like copy2 and apply ownership
        shutil.copystat(src, dst)
        apply_file_ownership(dst, src)

    def _run_parallel(
        self,
        items: list,
        worker_fn: Callable,
        max_workers: int,
        stop_check: Optional[Callable[[], bool]] = None,
        progress_callback: Optional[Callable] = None,
        active_callback: Optional[Callable] = None,
    ) -> List[Tuple[str, bool, Optional[str]]]:
        """Run worker_fn on each item in parallel with throttled submission.

        Mirrors the throttled ThreadPoolExecutor pattern from FileMover._execute_move_commands.
        Only max_workers tasks are in-flight at once; 1-second timeout on wait() for responsive
        stop checking.

        Args:
            items: List of items to process.
            worker_fn: Callable(item) -> (path, success, error_msg).
            max_workers: Number of concurrent workers.
            stop_check: Optional callable returning True to request stop.
            progress_callback: Optional (completed_count, total, filename) callback.
            active_callback: Optional callback receiving list of in-flight basenames.

        Returns:
            List of (path, success, error_msg) tuples.
        """
        results: List[Tuple[str, bool, Optional[str]]] = []
        completed_count = 0
        total = len(items)
        future_to_item: dict = {}       # Map future -> original item path
        active_basenames: list = []     # Ordered list of in-flight basenames

        def _notify_active():
            if active_callback:
                active_callback(list(active_basenames))

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            pending: set = set()
            item_iter = iter(items)
            all_submitted = False
            stopped = False

            while True:
                # Check for stop request
                if stop_check and stop_check():
                    stopped = True
                    for f in pending:
                        f.cancel()
                    break

                # Submit new tasks up to max_workers
                while not all_submitted and len(pending) < max_workers:
                    try:
                        item = next(item_iter)
                        future = executor.submit(worker_fn, item)
                        pending.add(future)
                        future_to_item[future] = item
                        active_basenames.append(os.path.basename(item))
                        _notify_active()
                    except StopIteration:
                        all_submitted = True
                        break

                if not pending:
                    break

                # Wait for at least one task to complete (1s timeout for stop checks)
                done, pending = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
                for future in done:
                    # Remove from active tracking
                    item_path = future_to_item.pop(future, "")
                    basename = os.path.basename(item_path) if item_path else ""
                    if basename in active_basenames:
                        active_basenames.remove(basename)

                    try:
                        result = future.result()
                        results.append(result)
                    except Exception as e:
                        results.append(("", False, str(e)))
                    completed_count += 1
                    if progress_callback:
                        path = results[-1][0] or ""
                        progress_callback(
                            completed_count, total,
                            os.path.basename(path) if path else ""
                        )

                # Notify after processing all done futures
                if done:
                    _notify_active()

            # Wait for in-progress tasks on stop (up to 30s safety timeout)
            if stopped and pending:
                active_basenames.clear()
                _notify_active()
                done, still_pending = wait(pending, timeout=30.0)
                for future in done:
                    try:
                        results.append(future.result())
                    except Exception as e:
                        results.append(("", False, str(e)))
                for future in still_pending:
                    results.append(("", False, "Timed out waiting for task"))

        return results

    def get_cache_files(self) -> Set[str]:
        """Get all files currently on cache (videos, subtitles, artwork, metadata, etc.)"""
        cache_dirs, _ = self._get_paths()
        cache_files = set()

        def _walk_error(err):
            logging.warning(f"Permission error scanning directory: {err}")

        for cache_dir in cache_dirs:
            if os.path.exists(cache_dir):
                for root, dirs, files in os.walk(cache_dir, onerror=_walk_error):
                    # Prune excluded directories (modifying dirs in-place skips them)
                    dirs[:] = [d for d in dirs if not self._should_skip_directory(d)]
                    for f in files:
                        if not f.startswith('.'):
                            cache_files.add(os.path.join(root, f))

        return cache_files

    def get_exclude_files(self) -> Set[str]:
        """Get all files in exclude list (translated to container paths for comparison)"""
        exclude_files = set()
        if self.exclude_file.exists():
            try:
                with open(self.exclude_file, 'r', encoding='utf-8') as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            # Translate host paths back to container paths for comparison
                            container_path = self._translate_host_to_container_path(line)
                            exclude_files.add(container_path)
            except IOError:
                pass
        return exclude_files

    def get_timestamp_files(self) -> Set[str]:
        """Get all files in timestamps"""
        timestamp_files = set()
        if self.timestamps_file.exists():
            try:
                with open(self.timestamps_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    timestamp_files = set(data.keys())
            except (json.JSONDecodeError, IOError):
                pass
        return timestamp_files

    def get_released_files(self) -> Set[str]:
        """Get cache paths PlexCache released to the Unraid mover.

        A released file is deliberately absent from the exclude list: PlexCache
        handed relocation to the mover and stopped protecting it, without
        moving any bytes. So it is neither an untracked file that needs
        fixing nor — once the mover finally takes it — a stale timestamp entry.
        Treating it as either turns the feature working correctly into a
        recurring health warning.

        Sidecars inherit their parent's released state, so associated_files are
        expanded out.
        """
        released: Set[str] = set()
        if not self.timestamps_file.exists():
            return released
        try:
            with open(self.timestamps_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (json.JSONDecodeError, IOError):
            return released

        if not isinstance(data, dict):
            return released

        for path, entry in data.items():
            if isinstance(entry, dict) and "released_at" in entry:
                released.add(path)
                associated = entry.get("associated_files", [])
                if isinstance(associated, list):
                    released.update(associated)
        return released

    def _cache_to_array_path(self, cache_file: str) -> Optional[str]:
        """Convert a cache file path to its corresponding array path"""
        cache_dirs, array_dirs = self._get_paths()
        for i, cache_dir in enumerate(cache_dirs):
            if cache_file.startswith(cache_dir):
                return cache_file.replace(cache_dir, array_dirs[i], 1)
        return None

    def _array_to_cache_path(self, array_file: str) -> Optional[str]:
        """Convert an array file path to its corresponding cache path"""
        cache_dirs, array_dirs = self._get_paths()
        for i, array_dir in enumerate(array_dirs):
            if array_file.startswith(array_dir):
                return array_file.replace(array_dir, cache_dirs[i], 1)
        return None

    def _group_untracked_by_video(self, files: List[UntrackedFile],
                                  known_videos: Iterable[str] = ()) -> List[dict]:
        """Group untracked files: each video with its own sidecars, the rest by folder.

        A sidecar goes with the video it is named after. One named after a
        video that isn't untracked (``known_videos``: cache-form paths of every
        video on the cache or the array) belongs to that one, so it is left
        with the folder's other files. That keeps a season's .nfo files from
        piling up under its one new episode (#252). Files named after no video,
        such as poster.jpg, go with the untracked video when it is the only one
        in the folder.
        """
        def stem(path: str) -> str:
            return os.path.splitext(os.path.basename(path))[0]

        def identity(path: str) -> str:
            # An upgraded movie's old and new file are one video here. Names
            # that start with "[" have no identity left, so use the stem.
            return get_media_identity(path) or stem(path)

        untracked_videos: Dict[str, List[str]] = {}
        for f in files:
            if is_video_file(f.filename):
                untracked_videos.setdefault(os.path.dirname(f.cache_path), []).append(f.cache_path)

        # Per folder with an untracked video: stem -> untracked video, or None
        # when the stem is a video that isn't untracked.
        owners: Dict[str, Dict[str, Optional[str]]] = {
            d: {stem(v): v for v in reversed(videos)} for d, videos in untracked_videos.items()}
        identities = {d: {identity(v) for v in videos} for d, videos in untracked_videos.items()}
        for video in known_videos:
            directory = os.path.dirname(video)
            if directory in owners:
                owners[directory].setdefault(stem(video), None)
                identities[directory].add(identity(video))

        def group_key(f: UntrackedFile) -> str:
            directory = os.path.dirname(f.cache_path)
            if directory not in owners:
                return directory
            if is_video_file(f.filename):
                return f.cache_path
            # Longest stem first, so "Movie 1.5.nfo" isn't given to "Movie 1"
            for end in range(len(f.filename), 0, -1):
                candidate = f.filename[:end]
                if candidate in owners[directory] and name_matches_video_stem(f.filename, candidate):
                    return owners[directory][candidate] or directory
            if len(identities[directory]) > 1:
                return directory
            video = untracked_videos[directory][0]
            episode = parse_show_episode(f.filename)
            if episode and episode != parse_show_episode(os.path.basename(video)):
                return directory  # another episode's, whose video is gone
            return video

        result = []
        for _, members in group_ordered(files, group_key):
            primary = next((f for f in members if is_video_file(f.filename)), members[0])
            children = [f for f in members if f is not primary]
            result.append({
                "primary": primary,
                "children": children,
                "total_size_display": (format_bytes(sum(f.size for f in members))
                                       if children else primary.size_display),
                "folder": os.path.basename(os.path.dirname(primary.cache_path)) if children else None,
            })
        return result

    def _known_videos(self, untracked: List[UntrackedFile], cache_files: Set[str],
                      array_files: Set[str], plexcached_files: Set[str]) -> List[str]:
        """Cache-form paths of the videos on the cache or the array, for the
        folders that hold an untracked video. ``.plexcached`` backups count as
        the video they back up."""
        array_to_cache: Dict[str, str] = {}
        for f in untracked:
            if is_video_file(f.filename):
                array_path = self._cache_to_array_path(f.cache_path)
                if array_path:
                    array_to_cache[os.path.dirname(array_path)] = os.path.dirname(f.cache_path)

        videos = [p for p in cache_files if is_video_file(p)]
        for path in chain(array_files, (p[:-len(PLEXCACHED_EXTENSION)] for p in plexcached_files)):
            directory = array_to_cache.get(os.path.dirname(path))
            if directory and is_video_file(path):
                videos.append(os.path.join(directory, os.path.basename(path)))
        return videos

    @staticmethod
    def _split_untracked_groups(groups: List[dict]) -> Tuple[List[dict], List[dict]]:
        """Split grouped untracked files into video groups and everything else.

        ``_group_untracked_by_video`` makes the video the primary of its group,
        so a group whose primary is not a video holds no untracked video.
        """
        videos, others = [], []
        for group in groups:
            ext = os.path.splitext(group["primary"].filename)[1].lower()
            (videos if ext in VIDEO_EXTENSIONS else others).append(group)
        return videos, others

    @staticmethod
    def _summarize_untracked_groups(groups: List[dict], max_types: int = 4) -> Tuple[int, str, List[str]]:
        """Count, total size and most common file types of a list of groups."""
        files = [f for group in groups for f in [group["primary"], *group["children"]]]
        types: Dict[str, int] = {}
        for f in files:
            ext = os.path.splitext(f.filename)[1].lower() or "no extension"
            types[ext] = types.get(ext, 0) + 1
        ranked = sorted(types.items(), key=lambda item: (-item[1], item[0]))
        labels = [f"{ext} {count:,}" for ext, count in ranked[:max_types]]
        if len(ranked) > max_types:
            rest = len(ranked) - max_types
            labels.append(f"{rest} more type{'s' if rest != 1 else ''}")
        return len(files), format_bytes(sum(f.size for f in files)), labels

    def _check_plexcached_backup(self, cache_file: str) -> tuple:
        """Check if a .plexcached backup exists on array for a cache file"""
        array_file = self._cache_to_array_path(cache_file)
        if not array_file:
            return False, None

        plexcached_file = array_file + ".plexcached"
        return os.path.exists(plexcached_file), plexcached_file

    def _check_array_duplicate(self, cache_file: str) -> tuple:
        """Check if the same file already exists on the array (duplicate)"""
        array_file = self._cache_to_array_path(cache_file)
        if not array_file:
            return False, None

        return os.path.exists(array_file), array_file

    def run_full_audit(self) -> AuditResults:
        """Run a complete audit and return all results.

        Performance: on large libraries the old implementation issued one
        ``os.path.exists`` call per cache file per check (backup + duplicate +
        second duplicates pass), totalling ~4 probes per file.  Each probe can
        block on Unraid array spinup and, on a 1.23M-file library, took ~26
        minutes per audit cycle — saturating the 5-minute refresh thread.

        This version walks the array disks exactly once (inside
        ``_get_orphaned_plexcached``), builds an ``array_files_set`` and a
        ``plexcached_set`` along the way, and answers every backup/duplicate
        question with O(1) set lookups.  It also collapses the old separate
        "find duplicates" pass into the main cache-file loop so cache files
        are iterated exactly once.  See
        https://github.com/StudioNirin/PlexCache-R/issues/136.
        """
        audit_start = time.monotonic()

        phase_start = time.monotonic()
        cache_files = self.get_cache_files()
        exclude_files = self.get_exclude_files()
        timestamp_files = self.get_timestamp_files()
        released_files = self.get_released_files()
        scan_duration = time.monotonic() - phase_start

        results = AuditResults(
            cache_file_count=len(cache_files),
            exclude_entry_count=len(exclude_files),
            timestamp_entry_count=len(timestamp_files),
            excluded_on_cache_count=len(exclude_files & cache_files),
        )

        # Walk the array exactly once: collects orphaned/extensionless files and
        # returns the full array_files_set / plexcached_set used below for O(1)
        # lookups in place of per-file os.path.exists probes.
        phase_start = time.monotonic()
        (results.orphaned_plexcached,
         results.extensionless_files,
         array_files_set,
         plexcached_set) = self._get_orphaned_plexcached(cache_files=cache_files)
        walk_duration = time.monotonic() - phase_start

        now = datetime.now()
        # Cutoff for "invalid" timestamps - before year 2000 or in the future
        min_valid_date = datetime(2000, 1, 1)

        # Single pass over cache files: detect untracked + duplicate in one loop.
        phase_start = time.monotonic()
        for cache_path in cache_files:
            array_path = self._cache_to_array_path(cache_path)
            has_dup = bool(array_path) and array_path in array_files_set
            backup_path = (array_path + PLEXCACHED_EXTENSION) if array_path else None
            has_backup = bool(backup_path) and backup_path in plexcached_set

            # Duplicates: on both cache AND array
            if has_dup:
                try:
                    dup_size = os.path.getsize(cache_path)
                except OSError:
                    dup_size = 0
                results.duplicates.append(DuplicateFile(
                    cache_path=cache_path,
                    array_path=array_path,
                    filename=os.path.basename(cache_path),
                    size=dup_size,
                    size_display=format_bytes(dup_size)
                ))

            # Untracked: on cache but not in exclude list. Released files are
            # untracked on purpose — flagging them would recommend
            # sync_to_array (the exact array write release avoids) and let the
            # bulk "Add to Exclude" action silently re-protect them.
            if cache_path in exclude_files or cache_path in released_files:
                continue

            filename = os.path.basename(cache_path)
            has_invalid_timestamp = False
            try:
                stat_info = os.stat(cache_path)
                size = stat_info.st_size

                # Use st_ctime (change time) for age detection on Linux/Unraid.
                # Radarr/Sonarr preserve the original release mtime when downloading,
                # but st_ctime is updated when the file is created on this filesystem.
                # This gives us the actual "download time" not the release date.
                #
                # On Windows, st_ctime is creation time (also what we want).
                # Fall back to st_mtime if st_ctime is somehow unavailable.
                file_timestamp = stat_info.st_ctime or stat_info.st_mtime
                created_at = datetime.fromtimestamp(file_timestamp) if file_timestamp else None
                age_days = (now - created_at).total_seconds() / 86400 if created_at else 999

                # Detect invalid timestamps (future dates or very old dates)
                if created_at and (created_at > now or created_at < min_valid_date):
                    has_invalid_timestamp = True
                    age_days = 999  # Treat as unknown age
                elif age_days < 0:
                    has_invalid_timestamp = True
                    age_days = 999
            except OSError:
                size = 0
                created_at = None
                age_days = 999

            recommended = "fix_with_backup" if (has_backup or has_dup) else "sync_to_array"

            results.untracked_files.append(UntrackedFile(
                cache_path=cache_path,
                filename=filename,
                size=size,
                size_display=format_bytes(size),
                has_plexcached_backup=has_backup,
                backup_path=backup_path if has_backup else None,
                has_array_duplicate=has_dup,
                array_path=array_path if has_dup else None,
                recommended_action=recommended,
                created_at=created_at,
                age_days=age_days,
                has_invalid_timestamp=has_invalid_timestamp
            ))
        main_loop_duration = time.monotonic() - phase_start

        # Sort untracked files by filename (default)
        results.untracked_files.sort(key=lambda f: f.filename.lower())

        # Each untracked video with its own sidecars; files that belong to no
        # untracked video are summarised and listed separately.
        (results.grouped_untracked,
         results.other_untracked_groups) = self._split_untracked_groups(
            self._group_untracked_by_video(
                results.untracked_files,
                self._known_videos(results.untracked_files, cache_files, array_files_set, plexcached_set)))
        (results.other_untracked_count,
         results.other_untracked_size_display,
         results.other_untracked_types) = self._summarize_untracked_groups(
            results.other_untracked_groups)

        # Find stale exclude entries (in exclude but not on cache)
        results.stale_exclude_entries = sorted(list(exclude_files - cache_files))

        # Check if stale entries are actually media upgrades (Sonarr/Radarr file swaps).
        # Honours auto_transfer_upgrades: the audit runs on a schedule, so this is
        # the automatic behaviour the setting names. The manual endpoint
        # (POST /api/check-upgrades) stays available either way, since clicking it
        # is an explicit request rather than something happening on its own.
        if results.stale_exclude_entries and self._load_settings().get('auto_transfer_upgrades', True):
            try:
                from web.services.cache_service import get_cache_service
                cache_service = get_cache_service()
                upgrade_result = cache_service.check_for_upgrades(results.stale_exclude_entries)
                if upgrade_result.get("upgrades_resolved", 0) > 0:
                    # Recompute stale entries after upgrade resolution
                    exclude_files = self.get_exclude_files()
                    timestamp_files = self.get_timestamp_files()
                    results.stale_exclude_entries = sorted(list(exclude_files - cache_files))
            except Exception as e:
                logging.warning(f"Upgrade check during audit failed (non-fatal): {e}")

        # Find stale timestamp entries (in timestamps but not on cache).
        # A released entry whose file is gone means the Unraid mover did its
        # job — that is the feature succeeding, not tracking debris.
        results.stale_timestamp_entries = sorted(
            list(timestamp_files - cache_files - released_files)
        )

        # Flag pinned files that are on cache but missing from the exclude
        # list — the Unraid mover would move them back on the next run,
        # silently violating the "pinned = always cached" contract.
        pinned_cache_paths = self._get_pinned_cache_paths()
        if pinned_cache_paths:
            results.pinned_missing_from_exclude = sorted(
                list((pinned_cache_paths & cache_files) - exclude_files)
            )

        results.duplicates.sort(key=lambda f: f.size, reverse=True)

        # Calculate health status
        results.calculate_health_status()

        total_duration = time.monotonic() - audit_start
        logging.info(
            "run_full_audit: %d cache files, %d untracked, %d duplicates, "
            "%d orphaned .plexcached in %.2fs",
            len(cache_files), len(results.untracked_files),
            len(results.duplicates), len(results.orphaned_plexcached),
            total_duration,
        )
        logging.debug(
            "run_full_audit phases: scan=%.2fs array_walk=%.2fs main_loop=%.2fs",
            scan_duration, walk_duration, main_loop_duration,
        )

        return results

    def _get_orphaned_plexcached(
        self,
        cache_files: Optional[Set[str]] = None,
    ) -> Tuple[List[OrphanedBackup], List[ExtensionlessFile], Set[str], Set[str]]:
        """Find .plexcached files on array that need cleanup, plus extensionless duplicates.

        Walks every array directory exactly once and also returns two sets built
        during the walk so callers (notably ``run_full_audit``) can answer
        "does this array file exist?" / "does a .plexcached backup exist?"
        questions with O(1) lookups instead of per-file ``os.path.exists`` probes.

        Args:
            cache_files: Optional pre-computed cache file set. When omitted it is
                derived via ``get_cache_files()`` (kept for backwards compatibility
                with callers that invoke this helper directly).

        Returns:
            Tuple of:
              1. Backup list with types: "orphaned", "redundant", "superseded",
                 "malformed", "repairable"
              2. Extensionless files with matching media siblings
              3. ``array_files_set`` — every non-``.plexcached`` file visited on
                 the array (full paths)
              4. ``plexcached_set`` — every ``.plexcached`` file visited on the
                 array (full paths)
        """
        cache_dirs, array_dirs = self._get_paths()
        if cache_files is None:
            cache_files = self.get_cache_files()
        backups_to_cleanup = []
        extensionless_files = []
        array_files_set: Set[str] = set()
        plexcached_set: Set[str] = set()

        for i, array_dir in enumerate(array_dirs):
            if not os.path.exists(array_dir):
                continue

            cache_dir = cache_dirs[i]

            for root, dirs, files in os.walk(array_dir):
                # Prune excluded directories
                dirs[:] = [d for d in dirs if not self._should_skip_directory(d)]
                file_set = set(files)  # O(1) sibling lookups

                # Populate the global sets used by run_full_audit for O(1) lookups.
                # We ignore hidden dotfiles to match get_cache_files() behavior.
                for name in files:
                    if name.startswith('.'):
                        continue
                    full = os.path.join(root, name)
                    if name.endswith(PLEXCACHED_EXTENSION):
                        plexcached_set.add(full)
                    else:
                        array_files_set.add(full)
                for f in files:
                    if f.endswith('.plexcached'):
                        plexcached_path = os.path.join(root, f)
                        try:
                            original_name = _strip_plexcached(f)
                        except ValueError:
                            # Malformed .plexcached (no file extension)
                            # Check if a sibling file exists — if so, we can repair the backup
                            # by renaming e.g. "Name.plexcached" → "Name.mkv.plexcached"
                            #
                            # The sibling may be on the array (file_set) OR on the cache
                            # (cache_files). After Sonarr/Radarr renames, the file typically
                            # lives on cache while the malformed .plexcached is on the array.
                            stem = f[:-len(PLEXCACHED_EXTENSION)]  # strip .plexcached
                            repair_ext = None
                            # Search for any sibling file that shares this stem
                            for candidate in file_set:
                                if candidate.startswith(stem) and candidate != f:
                                    _, cand_ext = os.path.splitext(candidate)
                                    if cand_ext and candidate == stem + cand_ext:
                                        repair_ext = cand_ext
                                        break
                            if not repair_ext:
                                # Check corresponding cache paths
                                for cache_file in cache_files:
                                    cache_basename = os.path.basename(cache_file)
                                    if cache_basename.startswith(stem) and cache_basename != f:
                                        _, cand_ext = os.path.splitext(cache_basename)
                                        if cand_ext and cache_basename == stem + cand_ext:
                                            repair_ext = cand_ext
                                            break

                            try:
                                size = os.path.getsize(plexcached_path)
                            except OSError:
                                size = 0

                            if repair_ext:
                                # Repairable: media sibling found — can auto-fix by adding extension
                                repaired_name = stem + repair_ext + PLEXCACHED_EXTENSION
                                repair_target = os.path.join(root, repaired_name)
                                logging.info(f"Repairable .plexcached file: {f} → {repaired_name}")
                                backups_to_cleanup.append(OrphanedBackup(
                                    plexcached_path=plexcached_path,
                                    original_filename=f,
                                    size=size,
                                    size_display=format_bytes(size),
                                    restore_path="",
                                    backup_type="repairable",
                                    repair_path=repair_target,
                                ))
                            else:
                                # Truly malformed — no sibling to infer extension from
                                logging.warning(f"Malformed .plexcached file (no file extension): {f}")
                                backups_to_cleanup.append(OrphanedBackup(
                                    plexcached_path=plexcached_path,
                                    original_filename=f,
                                    size=size,
                                    size_display=format_bytes(size),
                                    restore_path="",
                                    backup_type="malformed",
                                ))
                            continue
                        original_array_path = os.path.join(root, original_name)

                        # Find corresponding cache path
                        relative_path = os.path.relpath(original_array_path, array_dir)
                        cache_path = os.path.join(cache_dir, relative_path)
                        cache_directory = os.path.dirname(cache_path)

                        # Skip if file is still actively cached (has cache copy)
                        if cache_path in cache_files:
                            continue

                        # Check if original exists on array
                        original_exists = os.path.exists(original_array_path)

                        if original_exists:
                            # Redundant backup: original was restored but .plexcached not cleaned up
                            # Safe to delete - the original file is already on the array
                            try:
                                size = os.path.getsize(plexcached_path)
                            except OSError:
                                size = 0

                            backups_to_cleanup.append(OrphanedBackup(
                                plexcached_path=plexcached_path,
                                original_filename=original_name,
                                size=size,
                                size_display=format_bytes(size),
                                restore_path=original_array_path,
                                backup_type="redundant"
                            ))
                        else:
                            # Orphaned backup: no cache file AND no original
                            # Check if this backup has been superseded by a newer version
                            # (e.g., Sonarr/Radarr upgraded from HDTV to WEB-DL)
                            replacement = self._find_replacement_file(
                                original_name, cache_directory, cache_files
                            )

                            try:
                                size = os.path.getsize(plexcached_path)
                            except OSError:
                                size = 0

                            if replacement:
                                # Superseded backup - flag for user review instead of auto-deleting
                                # The upgraded file exists on cache, so this old backup is no longer needed
                                backups_to_cleanup.append(OrphanedBackup(
                                    plexcached_path=plexcached_path,
                                    original_filename=original_name,
                                    size=size,
                                    size_display=format_bytes(size),
                                    restore_path=original_array_path,
                                    backup_type="superseded",
                                    replacement_file=replacement
                                ))
                            else:
                                # Truly orphaned - no replacement exists
                                backups_to_cleanup.append(OrphanedBackup(
                                    plexcached_path=plexcached_path,
                                    original_filename=original_name,
                                    size=size,
                                    size_display=format_bytes(size),
                                    restore_path=original_array_path,
                                    backup_type="orphaned"
                                ))
                    else:
                        # Check for extensionless files with matching media siblings
                        # (created by malformed .plexcached restores that stripped the extension)
                        _, ext = os.path.splitext(f)
                        if ext.lower() not in VIDEO_EXTENSIONS:
                            for media_ext in VIDEO_EXTENSIONS:
                                sibling_name = f + media_ext
                                if sibling_name in file_set:
                                    file_path = os.path.join(root, f)
                                    sibling_path = os.path.join(root, sibling_name)
                                    try:
                                        size = os.path.getsize(file_path)
                                        sibling_size = os.path.getsize(sibling_path)
                                    except OSError:
                                        size = 0
                                        sibling_size = 0
                                    # Only flag files >= 1MB to avoid noise from small metadata files
                                    if size >= 1_000_000:
                                        extensionless_files.append(ExtensionlessFile(
                                            file_path=file_path,
                                            filename=f,
                                            size=size,
                                            size_display=format_bytes(size),
                                            matching_media_file=sibling_name,
                                            matching_media_path=sibling_path,
                                            size_match=size == sibling_size and size > 0,
                                        ))
                                    break

        backups_to_cleanup.sort(key=lambda f: f.size, reverse=True)
        extensionless_files.sort(key=lambda f: f.size, reverse=True)
        return backups_to_cleanup, extensionless_files, array_files_set, plexcached_set

    def _find_replacement_file(self, original_name: str, cache_directory: str,
                               cache_files: Set[str]) -> Optional[str]:
        """Check if a replacement file exists for a .plexcached backup.

        This detects Sonarr/Radarr upgrades where the old file was replaced
        with a newer/better quality version.

        Args:
            original_name: Original filename (without .plexcached suffix)
            cache_directory: The cache directory where the file would be
            cache_files: Set of all cache files

        Returns:
            Path to replacement file if found, None otherwise
        """
        import re

        # Extract the base pattern (show/movie name + episode info)
        # TV: "Show Name - S01E02 - Episode Title [quality]..." -> "Show Name - S01E02"
        # Movie: "Movie Name (2024) - [quality]..." -> "Movie Name (2024)"

        # Try TV show pattern first: "Name - S##E##"
        tv_match = re.match(r'^(.+ - S\d{2}E\d{2})', original_name)
        if tv_match:
            base_pattern = tv_match.group(1)
        else:
            # Try movie pattern: "Name (Year)" or just take everything before the first "["
            movie_match = re.match(r'^(.+?\(\d{4}\))', original_name)
            if movie_match:
                base_pattern = movie_match.group(1)
            else:
                # Fallback: everything before first " - [" or " ["
                bracket_match = re.match(r'^(.+?)(?:\s*-\s*\[|\s*\[)', original_name)
                if bracket_match:
                    base_pattern = bracket_match.group(1).strip()
                else:
                    return None  # Can't determine pattern

        # Look for files in the same cache directory that match the base pattern
        if not os.path.exists(cache_directory):
            return None

        for cache_file in cache_files:
            if cache_file.startswith(cache_directory + os.sep):
                cache_filename = os.path.basename(cache_file)
                # Check if it's a different file but same show/episode
                if cache_filename != original_name and cache_filename.startswith(base_pattern):
                    return cache_file

        return None

    def get_health_summary(self) -> Dict[str, Any]:
        """Get a quick health summary for dashboard widget"""
        results = self.run_full_audit()

        # Load cached duplicate scan results (zero API overhead)
        duplicate_count = 0
        duplicate_orphan_count = 0
        duplicate_orphan_bytes_display = None
        try:
            from web.services.duplicate_service import get_duplicate_service
            dup_results = get_duplicate_service().load_scan_results_filtered()
            if dup_results is not None:
                duplicate_count = dup_results.duplicate_count
                duplicate_orphan_count = dup_results.orphan_count
                duplicate_orphan_bytes_display = dup_results.orphan_bytes_display
        except Exception:
            pass  # Duplicate data is advisory — never block health summary

        return {
            "status": results.health_status,
            "total_issues": results.total_issues,
            "untracked_count": len(results.untracked_files),
            "orphaned_count": len(results.orphaned_plexcached),
            "stale_exclude_count": len(results.stale_exclude_entries),
            "stale_timestamp_count": len(results.stale_timestamp_entries),
            "cache_files": results.cache_file_count,
            "protected_files": results.exclude_entry_count,
            "duplicate_count": duplicate_count,
            "duplicate_orphan_count": duplicate_orphan_count,
            "duplicate_orphan_bytes_display": duplicate_orphan_bytes_display,
        }

    # === Fix Actions ===

    def restore_plexcached(self, paths: List[str], dry_run: bool = True,
                            stop_check: Optional[Callable[[], bool]] = None,
                            progress_callback: Optional[Callable] = None,
                            bytes_progress_callback: Optional[Callable] = None,
                            max_workers: int = 1,
                            active_callback: Optional[Callable] = None) -> ActionResult:
        """Restore orphaned .plexcached files to their original names"""
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        # --- Parallel path ---
        if max_workers > 1 and not dry_run:
            def _restore_worker(plexcached_path: str) -> Tuple[str, bool, Optional[str]]:
                if not plexcached_path.endswith('.plexcached'):
                    return (plexcached_path, False, f"Not a .plexcached file: {os.path.basename(plexcached_path)}")
                try:
                    original_path = _strip_plexcached(plexcached_path)
                except ValueError as e:
                    return (plexcached_path, False, str(e))
                try:
                    if os.path.islink(original_path):
                        # Symlink at original location (from use_symlinks mode) - remove it, then restore
                        os.remove(original_path)
                        os.rename(plexcached_path, original_path)
                    elif os.path.exists(original_path):
                        os.remove(plexcached_path)
                    else:
                        os.rename(plexcached_path, original_path)
                    return (plexcached_path, True, None)
                except OSError as e:
                    return (plexcached_path, False, f"{os.path.basename(plexcached_path)}: {str(e)}")

            results = self._run_parallel(paths, _restore_worker, max_workers, stop_check, progress_callback, active_callback)

            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            return ActionResult(
                success=len(successful_paths) > 0,
                message=f"Restored {len(successful_paths)} backup file(s)",
                affected_count=len(successful_paths),
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path (dry_run or max_workers <= 1) ---
        affected = 0
        errors = []
        affected_paths = []

        for i, plexcached_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(plexcached_path))
            if not plexcached_path.endswith('.plexcached'):
                errors.append(f"Not a .plexcached file: {os.path.basename(plexcached_path)}")
                continue

            try:
                original_path = _strip_plexcached(plexcached_path)
            except ValueError as e:
                errors.append(str(e))
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    if os.path.islink(original_path):
                        # Symlink at original location (from use_symlinks mode) - remove it, then restore
                        os.remove(original_path)
                        os.rename(plexcached_path, original_path)
                        logging.debug(f"Removed symlink and restored: {plexcached_path}")
                    elif os.path.exists(original_path):
                        # Original exists - just delete the redundant backup
                        os.remove(plexcached_path)
                        logging.debug(f"Deleted redundant .plexcached (original exists): {plexcached_path}")
                    else:
                        os.rename(plexcached_path, original_path)
                    affected += 1
                    affected_paths.append(plexcached_path)
                except OSError as e:
                    errors.append(f"{os.path.basename(plexcached_path)}: {str(e)}")

        action = "Would restore" if dry_run else "Restored"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} backup file(s)",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def restore_all_plexcached(self, dry_run: bool = True, orphaned_only: bool = False, **kwargs) -> ActionResult:
        """Restore all orphaned .plexcached files

        Args:
            dry_run: If True, only simulate the restore
            orphaned_only: If True, only restore truly orphaned backups (not redundant ones)
        """
        backups, _, _, _ = self._get_orphaned_plexcached()

        if orphaned_only:
            # Filter to only include truly orphaned backups (not redundant)
            backups = [b for b in backups if b.backup_type == "orphaned"]

        paths = [b.plexcached_path for b in backups]
        return self.restore_plexcached(paths, dry_run, **kwargs)

    @staticmethod
    def _delete_message(action: str, deleted: int, failed: int) -> str:
        """Summary for a backup delete, naming the files it couldn't delete."""
        message = f"{action} {deleted} backup file(s)"
        if failed:
            message += f", {failed} not deleted"
        return message

    def delete_plexcached(self, paths: List[str], dry_run: bool = True,
                          stop_check: Optional[Callable[[], bool]] = None,
                          progress_callback: Optional[Callable] = None,
                          bytes_progress_callback: Optional[Callable] = None,
                          max_workers: int = 1,
                          active_callback: Optional[Callable] = None) -> ActionResult:
        """Delete orphaned .plexcached backup files (e.g., when no longer needed)"""
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        # --- Parallel path ---
        if max_workers > 1 and not dry_run:
            def _delete_worker(plexcached_path: str) -> Tuple[str, bool, Optional[str]]:
                if not plexcached_path.endswith('.plexcached'):
                    return (plexcached_path, False, f"Not a .plexcached file: {os.path.basename(plexcached_path)}")
                try:
                    # lexists: a .plexcached symlink whose target is gone still
                    # counts. os.remove() unlinks the link, never its target.
                    if os.path.lexists(plexcached_path):
                        os.remove(plexcached_path)
                        return (plexcached_path, True, None)
                    else:
                        return (plexcached_path, False, f"{os.path.basename(plexcached_path)}: File not found")
                except OSError as e:
                    return (plexcached_path, False, f"{os.path.basename(plexcached_path)}: {str(e)}")

            results = self._run_parallel(paths, _delete_worker, max_workers, stop_check, progress_callback, active_callback)

            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            return ActionResult(
                success=len(successful_paths) > 0,
                message=self._delete_message("Deleted", len(successful_paths), len(errors)),
                affected_count=len(successful_paths),
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path (dry_run or max_workers <= 1) ---
        affected = 0
        errors = []
        affected_paths = []

        for i, plexcached_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(plexcached_path))
            if not plexcached_path.endswith('.plexcached'):
                errors.append(f"Not a .plexcached file: {os.path.basename(plexcached_path)}")
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    if os.path.lexists(plexcached_path):  # see the parallel worker
                        os.remove(plexcached_path)
                        affected += 1
                        affected_paths.append(plexcached_path)
                    else:
                        errors.append(f"{os.path.basename(plexcached_path)}: File not found")
                except OSError as e:
                    errors.append(f"{os.path.basename(plexcached_path)}: {str(e)}")

        action = "Would delete" if dry_run else "Deleted"
        return ActionResult(
            success=len(errors) == 0,
            message=self._delete_message(action, affected, len(errors)),
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def delete_all_plexcached(self, dry_run: bool = True, **kwargs) -> ActionResult:
        """Delete all orphaned .plexcached files"""
        orphaned, _, _, _ = self._get_orphaned_plexcached()
        paths = [o.plexcached_path for o in orphaned]
        return self.delete_plexcached(paths, dry_run, **kwargs)

    def repair_plexcached(self, paths: List[str], dry_run: bool = True,
                          stop_check: Optional[Callable[[], bool]] = None,
                          progress_callback: Optional[Callable] = None,
                          bytes_progress_callback: Optional[Callable] = None,
                          max_workers: int = 1,
                          active_callback: Optional[Callable] = None) -> ActionResult:
        """Repair malformed .plexcached files by adding the missing media extension.

        Sonarr/Radarr renames treat .plexcached as the file extension, turning
        e.g. OldName.mkv.plexcached into NewName.plexcached (dropping .mkv).
        When a media sibling exists (NewName.mkv), we can repair the backup by
        renaming NewName.plexcached → NewName.mkv.plexcached.
        """
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        # Build a lookup from current path → repair target
        backups, _, _, _ = self._get_orphaned_plexcached()
        repair_map = {
            b.plexcached_path: b.repair_path
            for b in backups
            if b.backup_type == "repairable" and b.repair_path
        }

        affected = 0
        errors = []
        affected_paths = []

        for i, plexcached_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(plexcached_path))

            if not plexcached_path.endswith('.plexcached'):
                errors.append(f"Not a .plexcached file: {os.path.basename(plexcached_path)}")
                continue

            repair_target = repair_map.get(plexcached_path)
            if not repair_target:
                errors.append(f"{os.path.basename(plexcached_path)}: No repair target found")
                continue

            # Verify the media sibling still exists (on array or cache)
            # repair_target = "Name.mkv.plexcached", sibling = "Name.mkv"
            array_sibling = repair_target[:-len(PLEXCACHED_EXTENSION)]
            cache_sibling = self._array_to_cache_path(array_sibling)

            if not os.path.exists(array_sibling) and not (cache_sibling and os.path.exists(cache_sibling)):
                errors.append(f"{os.path.basename(plexcached_path)}: Media sibling no longer exists")
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    if os.path.exists(plexcached_path):
                        os.rename(plexcached_path, repair_target)
                        affected += 1
                        affected_paths.append(plexcached_path)
                        logging.info(f"Repaired: {os.path.basename(plexcached_path)} → {os.path.basename(repair_target)}")
                    else:
                        errors.append(f"{os.path.basename(plexcached_path)}: File not found")
                except OSError as e:
                    errors.append(f"{os.path.basename(plexcached_path)}: {str(e)}")

        action = "Would repair" if dry_run else "Repaired"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} backup file(s)",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def repair_all_plexcached(self, dry_run: bool = True, **kwargs) -> ActionResult:
        """Repair all repairable .plexcached files"""
        backups, _, _, _ = self._get_orphaned_plexcached()
        repairable = [b for b in backups if b.backup_type == "repairable"]
        paths = [b.plexcached_path for b in repairable]
        return self.repair_plexcached(paths, dry_run, **kwargs)

    def delete_extensionless_files(self, paths: List[str], dry_run: bool = True,
                                   stop_check: Optional[Callable[[], bool]] = None,
                                   progress_callback: Optional[Callable] = None,
                                   bytes_progress_callback: Optional[Callable] = None,
                                   max_workers: int = 1,
                                   active_callback: Optional[Callable] = None) -> ActionResult:
        """Delete extensionless duplicate files (from malformed .plexcached restores).

        Safety: Only deletes files that have no media extension AND have a matching
        media file sibling in the same directory.
        """
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        affected = 0
        errors = []
        affected_paths = []

        for i, file_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(file_path))

            filename = os.path.basename(file_path)
            _, ext = os.path.splitext(filename)

            # Safety check 1: Must not have a media extension
            if ext.lower() in VIDEO_EXTENSIONS:
                errors.append(f"{filename}: Has media extension, refusing to delete")
                continue

            # Safety check 2: Must have a matching media sibling
            has_sibling = False
            for media_ext in VIDEO_EXTENSIONS:
                if os.path.exists(file_path + media_ext):
                    has_sibling = True
                    break

            if not has_sibling:
                errors.append(f"{filename}: No matching media file found, refusing to delete")
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                        affected += 1
                        affected_paths.append(file_path)
                    else:
                        errors.append(f"{filename}: File not found")
                except OSError as e:
                    errors.append(f"{filename}: {str(e)}")

        action = "Would delete" if dry_run else "Deleted"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} extensionless file(s)",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def delete_all_extensionless(self, dry_run: bool = True, **kwargs) -> ActionResult:
        """Delete all extensionless duplicate files found on array"""
        _, extensionless, _, _ = self._get_orphaned_plexcached()
        paths = [f.file_path for f in extensionless]
        return self.delete_extensionless_files(paths, dry_run, **kwargs)

    def fix_with_backup(self, paths: List[str], dry_run: bool = True,
                        stop_check: Optional[Callable[[], bool]] = None,
                        progress_callback: Optional[Callable] = None,
                        bytes_progress_callback: Optional[Callable] = None,
                        max_workers: int = 1,
                        active_callback: Optional[Callable] = None) -> ActionResult:
        """Fix untracked files that have .plexcached backup - delete cache copy, restore backup"""
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        # --- Parallel path ---
        if max_workers > 1 and not dry_run:
            def _fix_worker(cache_path: str) -> Tuple[str, bool, Optional[str]]:
                try:
                    has_backup, backup_path = self._check_plexcached_backup(cache_path)
                    has_dup, _ = self._check_array_duplicate(cache_path)

                    if not has_backup and not has_dup:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: No backup or array copy found")

                    if has_backup and backup_path:
                        try:
                            original_array_path = _strip_plexcached(backup_path)
                        except ValueError as e:
                            return (cache_path, False, str(e))
                        os.rename(backup_path, original_array_path)

                    if os.path.exists(cache_path):
                        os.remove(cache_path)

                    return (cache_path, True, None)
                except OSError as e:
                    return (cache_path, False, f"{os.path.basename(cache_path)}: {str(e)}")

            results = self._run_parallel(paths, _fix_worker, max_workers, stop_check, progress_callback, active_callback)

            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            self._cleanup_empty_directories()

            return ActionResult(
                success=len(successful_paths) > 0,
                message=f"Fixed {len(successful_paths)} file(s) with backup",
                affected_count=len(successful_paths),
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path (dry_run or max_workers <= 1) ---
        affected = 0
        errors = []
        affected_paths = []

        for i, cache_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(cache_path))
            has_backup, backup_path = self._check_plexcached_backup(cache_path)
            has_dup, array_path = self._check_array_duplicate(cache_path)

            if not has_backup and not has_dup:
                errors.append(f"{os.path.basename(cache_path)}: No backup or array copy found")
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    # If it's a .plexcached backup, rename it back FIRST (safer order)
                    if has_backup and backup_path:
                        try:
                            original_array_path = _strip_plexcached(backup_path)
                        except ValueError as e:
                            errors.append(str(e))
                            continue
                        os.rename(backup_path, original_array_path)

                    # Delete cache copy
                    if os.path.exists(cache_path):
                        os.remove(cache_path)

                    affected += 1
                    affected_paths.append(cache_path)
                except OSError as e:
                    errors.append(f"{os.path.basename(cache_path)}: {str(e)}")

        if not dry_run:
            self._cleanup_empty_directories()

        action = "Would fix" if dry_run else "Fixed"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} file(s) with backup",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def _array_copy_matches(self, cache_path: str, array_path: str) -> Optional[str]:
        """Return the array-side file identical to the cache copy, if any.

        Checks the same-name array file first, then the .plexcached backup.
        Size is the test, as in the caching run's in-place upgrade check: a
        different size means the cache copy is a newer version (Sonarr/Radarr
        upgrade, Tdarr pass) that must not be thrown away.
        """
        cache_size = os.path.getsize(cache_path)
        for candidate in (array_path, array_path + PLEXCACHED_EXTENSION):
            if os.path.exists(candidate) and os.path.getsize(candidate) == cache_size:
                return candidate
        return None

    # Filesystems that store modification times coarsely (FAT keeps 2 seconds)
    # can make an untouched copy look slightly newer; ignore differences this small.
    _NEWER_MTIME_TOLERANCE_SECONDS = 2

    def _newer_array_copy(self, cache_path: str, array_path: str) -> Optional[str]:
        """Return the array-side file that was modified after the cache copy, if any.

        Caching keeps the original modification time (copystat on the cache
        copy, rename for the .plexcached backup), so an untouched pair has
        matching mtimes and whichever side a tool rewrote is the newer one.
        A newer array copy means the cache copy is stale and must not be
        copied over it.
        """
        cache_mtime = os.path.getmtime(cache_path)
        for candidate in (array_path, array_path + PLEXCACHED_EXTENSION):
            if (os.path.exists(candidate)
                    and os.path.getmtime(candidate) > cache_mtime + self._NEWER_MTIME_TOLERANCE_SECONDS):
                return candidate
        return None

    def _sync_one_to_array(self, cache_path: str, array_path: str,
                           bytes_progress_callback: Optional[Callable] = None) -> Optional[str]:
        """Move one cache file to the array. Returns an error message, or None on success.

        The cache copy is what the last tool wrote, so it wins unless the array
        already holds an identical copy. A newer cache copy is written to a
        partial name next to the target, verified, and renamed into place
        before the old backup and the cache copy are removed, so a failed copy
        leaves both versions where they were.
        """
        backup_path = array_path + PLEXCACHED_EXTENSION

        if not os.path.exists(cache_path):
            # Nothing on cache to move; finish restoring the backup if one is left.
            if os.path.exists(backup_path):
                if os.path.exists(array_path):
                    os.remove(backup_path)
                else:
                    os.rename(backup_path, array_path)
            return None

        match = self._array_copy_matches(cache_path, array_path)
        if match is not None:
            if match == backup_path:
                os.rename(backup_path, array_path)
            elif os.path.exists(backup_path):
                os.remove(backup_path)
                logging.debug(f"Deleted redundant .plexcached backup: {backup_path}")
            os.remove(cache_path)
            return None

        if self._newer_array_copy(cache_path, array_path) is not None:
            logging.warning(f"Array copy is newer than the cache copy, leaving both in place: "
                            f"{os.path.basename(cache_path)}")
            return "Array copy is newer than the cache copy, left both in place for review"

        if os.path.exists(array_path) or os.path.exists(backup_path):
            logging.info(f"Cache copy differs from the array copy, keeping the cache version: "
                         f"{os.path.basename(cache_path)}")

        create_dir_with_ownership(os.path.dirname(array_path), cache_path)
        partial_path = get_partial_cache_path(array_path)
        try:
            self._copy_with_progress(cache_path, partial_path, bytes_progress_callback)
            cache_size = os.path.getsize(cache_path)
            if os.path.getsize(partial_path) != cache_size:
                os.remove(partial_path)
                return "Size mismatch after copy"
            os.replace(partial_path, array_path)
        except OSError:
            if os.path.exists(partial_path):
                os.remove(partial_path)
            raise

        if os.path.exists(backup_path):
            os.remove(backup_path)
        os.remove(cache_path)
        return None

    def sync_to_array(self, paths: List[str], dry_run: bool = True,
                      stop_check: Optional[Callable[[], bool]] = None,
                      progress_callback: Optional[Callable] = None,
                      bytes_progress_callback: Optional[Callable] = None,
                      max_workers: int = 1,
                      active_callback: Optional[Callable] = None) -> ActionResult:
        """Move cache files to array - handles both files with and without backups.

        For each file (see ``_sync_one_to_array``):
        - If the array already holds an identical copy (.plexcached backup or
          same-name file of the same size): restore it, delete cache copy
        - If the array copy was modified after the cache copy, the cache copy
          is stale: leave both in place and report it for review
        - Otherwise the cache copy is the version to keep (a Sonarr/Radarr
          upgrade, a Tdarr pass, or no array copy at all): copy it to the
          array, verify, then remove the old backup and the cache copy
        """
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        # --- Parallel path ---
        if max_workers > 1 and not dry_run:
            # Pre-calculate total bytes for files that need actual copying
            total_bytes = 0
            for cache_path in paths:
                array_path = self._cache_to_array_path(cache_path)
                if array_path:
                    try:
                        if (self._array_copy_matches(cache_path, array_path) is None
                                and self._newer_array_copy(cache_path, array_path) is None):
                            total_bytes += os.path.getsize(cache_path)
                    except OSError:
                        pass

            aggregator = _ByteProgressAggregator(total_bytes, bytes_progress_callback) if total_bytes > 0 else None

            if bytes_progress_callback and total_bytes > 0:
                bytes_progress_callback(0, total_bytes)

            def _sync_worker(cache_path: str) -> Tuple[str, bool, Optional[str]]:
                try:
                    array_path = self._cache_to_array_path(cache_path)
                    if not array_path:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: Unknown path mapping")

                    worker_cb = aggregator.make_worker_callback() if aggregator else None
                    error = self._sync_one_to_array(cache_path, array_path, worker_cb)
                    if error:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: {error}")
                    return (cache_path, True, None)

                except OSError as e:
                    return (cache_path, False, f"{os.path.basename(cache_path)}: {str(e)}")

            results = self._run_parallel(paths, _sync_worker, max_workers, stop_check, progress_callback, active_callback)

            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            self._cleanup_empty_directories()

            return ActionResult(
                success=len(successful_paths) > 0,
                message=f"Moved {len(successful_paths)} file(s) to array",
                affected_count=len(successful_paths),
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path (dry_run or max_workers <= 1) ---
        affected = 0
        errors = []
        affected_paths = []

        for i, cache_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(cache_path))
            array_path = self._cache_to_array_path(cache_path)
            if not array_path:
                errors.append(f"{os.path.basename(cache_path)}: Unknown path mapping")
                continue

            if dry_run:
                affected += 1
            else:
                try:
                    error = self._sync_one_to_array(cache_path, array_path, bytes_progress_callback)
                    if error:
                        errors.append(f"{os.path.basename(cache_path)}: {error}")
                    else:
                        affected += 1
                        affected_paths.append(cache_path)
                except OSError as e:
                    errors.append(f"{os.path.basename(cache_path)}: {str(e)}")

        if not dry_run:
            self._cleanup_empty_directories()

        action = "Would move" if dry_run else "Moved"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} file(s) to array",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    def evict_files(self, cache_paths: List[str], dry_run: bool = False,
                    stop_check: Optional[Callable[[], bool]] = None,
                    progress_callback: Optional[Callable] = None,
                    bytes_progress_callback: Optional[Callable] = None,
                    max_workers: int = 1,
                    active_callback: Optional[Callable] = None) -> 'ActionResult':
        """Evict files from cache via the background runner.

        Delegates to CacheService.evict_file() per file, reporting progress.
        """
        from web.services import get_cache_service
        cache_service = get_cache_service()

        affected = 0
        errors = []
        affected_paths = []

        for i, cache_path in enumerate(cache_paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(cache_paths), os.path.basename(cache_path))

            result = cache_service.evict_file(cache_path)
            if result.get("success"):
                affected += 1
                affected_paths.append(cache_path)
            else:
                errors.append(f"{os.path.basename(cache_path)}: {result.get('message', 'Unknown error')}")

        return ActionResult(
            success=affected > 0,
            message=f"Evicted {affected} of {len(cache_paths)} file(s) from cache",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths,
        )

    def add_to_exclude(self, paths: List[str], dry_run: bool = True) -> ActionResult:
        """Add untracked cache files to exclude list (no backup created)"""
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        if dry_run:
            return ActionResult(
                success=True,
                message=f"Would add {len(paths)} file(s) to exclude list",
                affected_count=len(paths)
            )

        try:
            with open(self.exclude_file, 'a', encoding='utf-8') as f:
                for path in paths:
                    # Translate container paths to host paths for Unraid mover
                    host_path = self._translate_container_to_host_path(path)
                    f.write(host_path + '\n')

            return ActionResult(
                success=True,
                message=f"Added {len(paths)} file(s) to exclude list",
                affected_count=len(paths)
            )
        except IOError as e:
            return ActionResult(
                success=False,
                message=f"Error writing to exclude file: {str(e)}",
                errors=[str(e)]
            )

    def protect_with_backup(self, paths: List[str], dry_run: bool = True,
                            stop_check: Optional[Callable[[], bool]] = None,
                            progress_callback: Optional[Callable] = None,
                            bytes_progress_callback: Optional[Callable] = None,
                            max_workers: int = 1,
                            active_callback: Optional[Callable] = None) -> ActionResult:
        """Protect cache files by creating .plexcached backup on array and adding to exclude list"""
        logging.info(f"protect_with_backup called with {len(paths)} paths, dry_run={dry_run}")

        if not paths:
            logging.warning("protect_with_backup: No paths provided")
            return ActionResult(success=False, message="No paths provided")

        # --- Parallel path ---
        if max_workers > 1 and not dry_run:
            # Pre-calculate total bytes for files that need copying
            total_bytes = 0
            for cache_path in paths:
                array_path = self._cache_to_array_path(cache_path)
                if array_path and not os.path.exists(array_path + ".plexcached"):
                    try:
                        total_bytes += os.path.getsize(cache_path)
                    except OSError:
                        pass

            aggregator = _ByteProgressAggregator(total_bytes, bytes_progress_callback) if total_bytes > 0 else None

            # Signal initial byte total to runner
            if bytes_progress_callback and total_bytes > 0:
                bytes_progress_callback(0, total_bytes)

            def _protect_worker(cache_path: str) -> Tuple[str, bool, Optional[str]]:
                try:
                    array_path = self._cache_to_array_path(cache_path)
                    if not array_path:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: Unknown path mapping")

                    plexcached_path = array_path + ".plexcached"

                    if os.path.exists(plexcached_path):
                        logging.info(f"Backup already exists for {os.path.basename(cache_path)}")
                        return (cache_path, True, None)

                    array_dir = os.path.dirname(array_path)
                    create_dir_with_ownership(array_dir, cache_path)

                    cache_size = os.path.getsize(cache_path) if os.path.exists(cache_path) else 0
                    logging.info(f"Copying {os.path.basename(cache_path)} ({cache_size / (1024**3):.2f} GB) to array...")

                    worker_cb = aggregator.make_worker_callback() if aggregator else None
                    self._copy_with_progress(cache_path, plexcached_path, worker_cb)

                    # Verify copy
                    if os.path.exists(plexcached_path):
                        backup_size = os.path.getsize(plexcached_path)
                        if cache_size != backup_size:
                            os.remove(plexcached_path)
                            return (cache_path, False, f"{os.path.basename(cache_path)}: Copy verification failed")
                    else:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: Backup not created")

                    logging.info(f"Protected: {os.path.basename(cache_path)}")
                    return (cache_path, True, None)
                except (IOError, OSError) as e:
                    logging.exception(f"Error protecting {os.path.basename(cache_path)}: {e}")
                    return (cache_path, False, f"{os.path.basename(cache_path)}: {str(e)}")

            results = self._run_parallel(paths, _protect_worker, max_workers, stop_check, progress_callback, active_callback)

            # Phase 2: batch metadata for successful files
            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            if successful_paths:
                self._batch_add_to_exclude(successful_paths)
                self._batch_add_to_timestamps(successful_paths)

            affected = len(successful_paths)
            logging.info(f"protect_with_backup complete: Protected {affected} file(s), {len(errors)} errors")
            if errors:
                logging.warning(f"protect_with_backup errors: {errors}")
            return ActionResult(
                success=len(errors) == 0,
                message=f"Protected {affected} file(s) with array backup",
                affected_count=affected,
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path (dry_run or max_workers <= 1) ---
        affected = 0
        errors = []
        affected_paths = []

        for i, cache_path in enumerate(paths):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(paths), os.path.basename(cache_path))
            logging.debug(f"Processing path {i+1}/{len(paths)}: {cache_path}")

            # Get the array path equivalent
            array_path = self._cache_to_array_path(cache_path)
            if not array_path:
                logging.warning(f"Could not convert cache path to array path: {cache_path}")
                errors.append(f"{os.path.basename(cache_path)}: Unknown path mapping")
                continue

            plexcached_path = array_path + ".plexcached"
            logging.debug(f"Array path: {array_path}, plexcached_path: {plexcached_path}")

            if dry_run:
                affected += 1
            else:
                try:
                    # Check if backup already exists
                    backup_exists = os.path.exists(plexcached_path)

                    if backup_exists:
                        # Backup already exists - just add to exclude list and timestamps
                        logging.info(f"Backup already exists for {os.path.basename(cache_path)}, adding to exclude list")
                    else:
                        # Need to create backup - copy file to array
                        array_dir = os.path.dirname(array_path)
                        create_dir_with_ownership(array_dir, cache_path)

                        cache_size = os.path.getsize(cache_path) if os.path.exists(cache_path) else 0
                        logging.info(f"Copying {os.path.basename(cache_path)} ({cache_size / (1024**3):.2f} GB) to array...")

                        self._copy_with_progress(cache_path, plexcached_path, bytes_progress_callback)

                        # Verify copy
                        if os.path.exists(plexcached_path):
                            backup_size = os.path.getsize(plexcached_path)
                            if cache_size != backup_size:
                                os.remove(plexcached_path)
                                logging.error(f"Copy verification failed for {os.path.basename(cache_path)}: {cache_size} != {backup_size}")
                                errors.append(f"{os.path.basename(cache_path)}: Copy verification failed")
                                continue
                        else:
                            logging.error(f"Backup not created for {os.path.basename(cache_path)}")
                            errors.append(f"{os.path.basename(cache_path)}: Backup not created")
                            continue

                    # Add to exclude list (translate to host path for Unraid mover)
                    host_path = self._translate_container_to_host_path(cache_path)
                    with open(self.exclude_file, 'a', encoding='utf-8') as f:
                        f.write(host_path + '\n')

                    # Add to timestamps.json
                    self._add_to_timestamps(cache_path)

                    logging.info(f"Protected: {os.path.basename(cache_path)}")
                    affected += 1
                    affected_paths.append(cache_path)

                except (IOError, OSError) as e:
                    logging.exception(f"Error protecting {os.path.basename(cache_path)}: {e}")
                    errors.append(f"{os.path.basename(cache_path)}: {str(e)}")

        action = "Would protect" if dry_run else "Protected"
        logging.info(f"protect_with_backup complete: {action} {affected} file(s), {len(errors)} errors")
        if errors:
            logging.warning(f"protect_with_backup errors: {errors}")
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} {affected} file(s) with array backup",
            affected_count=affected,
            errors=errors,
            affected_paths=affected_paths
        )

    @staticmethod
    def _cache_pinned_message(verb: str, count: int, skipped: Dict[str, int]) -> str:
        """``skipped`` maps the reason, as worded in the message, to a file count."""
        message = f"{verb} {count} pinned file(s)"
        for reason, number in skipped.items():
            if number:
                message += f", {number} skipped {reason}"
        return message

    def _pinned_skip_reason(self, array_path: str) -> Optional[str]:
        """Why a normal run would leave this array file where it is, or None."""
        settings = self._load_settings()
        name = os.path.basename(array_path)
        try:
            links = os.stat(array_path).st_nlink
        except OSError as e:
            logging.debug(f"Could not check hard link count for {array_path}: {e}")
            links = 1
        if links > 1:
            if settings.get('hardlinked_files', 'skip') != 'move':
                logging.info(f"Skipping pinned {name}: it is hard-linked ({links} links), "
                             f"and hard-linked files are set to stay on the array")
                return "(hard-linked)"
        elif (settings.get('create_plexcached_backups', True)
                and name_bytes(name + PLEXCACHED_EXTENSION) > name_max(os.path.dirname(array_path))):
            logging.warning(f"Skipping pinned {name}: its name is too long to add "
                            f"{PLEXCACHED_EXTENSION} for the backup (#250)")
            return "(name too long for a .plexcached backup)"
        return None

    @staticmethod
    def _array_original(array_path: str) -> Optional[str]:
        """The array file to back up or remove once its cache copy is in place.

        A /mnt/user/ path (a share detected as ZFS pool-only) shows the cache
        copy as soon as that exists, so renaming or deleting there could hit
        the new copy. Use the array-direct file, as a normal run does; None
        when there isn't one.
        """
        if not array_path.startswith('/mnt/user/'):
            return array_path
        if not os.path.exists('/mnt/user0'):
            raise IOError("/mnt/user0 is not accessible, so the array file can't be backed up "
                          "safely. If running in Docker, mount /mnt/user0 as a volume.")
        user0_path = '/mnt/user0/' + array_path[len('/mnt/user/'):]
        return user0_path if os.path.isfile(user0_path) else None

    def _settle_pinned_original(self, original: str) -> Optional[int]:
        """Back up or remove the array file after its cache copy is in place.

        Follows a normal run: a symlink is removed, since a renamed link backs
        up nothing (#246); a hard-linked file loses this link only; otherwise
        it becomes ``.plexcached``, or is deleted when backups are off.
        Returns the inode of a removed hard link, for the move back.
        """
        name = os.path.basename(original)
        try:
            if os.path.islink(original):
                target = os.readlink(original)
                os.remove(original)
                logging.info(f"Removed symlink {name} -> {target} instead of keeping it as a .plexcached backup")
                return None
            info = os.stat(original)
            if info.st_nlink > 1:
                os.remove(original)
                logging.debug(f"Deleted array link (hard-linked file, seed copy preserved): {original}")
                return info.st_ino
            if self._load_settings().get('create_plexcached_backups', True):
                os.rename(original, original + PLEXCACHED_EXTENSION)
            else:
                os.remove(original)
                logging.debug(f"Deleted array file (backups disabled): {original}")
        except OSError as e:
            logging.warning(f"Cached {name}, but could not back up or remove the array original: {e}")
        return None

    def _cache_one_pinned(self, cache_path: str, array_path: str, source: str,
                          bytes_progress_callback: Optional[Callable] = None,
                          original_inodes: Optional[Dict[str, int]] = None) -> Optional[str]:
        """Copy one pinned file to the cache. Returns an error, or None once it's in place.

        Writes to a dot-prefixed partial name and renames it into place, as a
        normal run does: Plex reads the share through shfs, which prefers the
        pool copy, so the real name must never be visible empty or
        half-written (#207). A crash leaves only the partial, which the next
        run's stale-partial sweep removes.

        ``original_inodes`` collects cache path -> inode for hard-linked files.
        """
        name = os.path.basename(cache_path)
        # Before copying, so a file that can't be handled safely costs nothing
        original = self._array_original(array_path) if source == array_path else None
        create_dir_with_ownership(os.path.dirname(cache_path), source)
        src_size = os.path.getsize(source)
        partial_path = get_partial_cache_path(cache_path)
        try:
            self._copy_with_progress(source, partial_path, bytes_progress_callback)
            dst_size = os.path.getsize(partial_path)
            if dst_size != src_size:
                os.remove(partial_path)
                return f"{name}: Size mismatch ({src_size} vs {dst_size})"
            os.replace(partial_path, cache_path)
        except OSError:
            try:
                if os.path.exists(partial_path):
                    os.remove(partial_path)
            except OSError:
                pass
            raise

        if original:
            inode = self._settle_pinned_original(original)
            if inode is not None and original_inodes is not None:
                original_inodes[cache_path] = inode

        # "Use symlinks": keep the original location working for Plex. Unraid
        # shares already show the cache copy at that path.
        if (self._load_settings().get('use_symlinks', False)
                and not array_path.startswith(('/mnt/user/', '/mnt/user0/'))
                and (os.path.islink(array_path) or not os.path.exists(array_path))):
            FileMover._create_symlink(array_path, cache_path)
        return None

    def _playing_cache_paths(self) -> Set[str]:
        """Cache-form paths of the files Plex or Jellyfin is playing right now.

        A server that can't be asked is logged and left out, so Cache Pinned
        Now still runs when, say, Jellyfin is down.
        """
        try:
            from core.config import ConfigManager
            config = ConfigManager(str(self.settings_file))
            config.load_config(persist_updates=False)
        except Exception as e:
            logging.warning(f"Could not load settings to check what is playing: {e}")
            return set()

        plex_paths: List[str] = []
        if config.plex.plex_url and config.plex.plex_token:
            try:
                from plexapi.server import PlexServer
                plex = PlexServer(config.plex.plex_url, config.plex.plex_token, timeout=30)
                for session in plex.sessions():
                    plex_paths.extend(_plex_session_files(plex, session))
            except Exception as e:
                logging.warning(f"Could not check what Plex is playing, caching pinned files anyway: "
                                f"{type(e).__name__}: {e}")
        if config.jellyfin.enabled:
            from core.jellyfin_api import JellyfinManager
            jellyfin = JellyfinManager(url=config.jellyfin.url, api_key=config.jellyfin.api_key,
                                       path_mappings=config.jellyfin.path_mappings)
            # Already Plex-form paths; logs its own warning on failure
            plex_paths.extend(jellyfin.get_active_sessions().paths)

        from web.services.pinned_service import PinnedService
        path_mappings = self._load_settings().get("path_mappings", []) or []
        playing = {PinnedService._plex_to_cache(p, path_mappings) for p in plex_paths}
        playing.discard(None)
        return playing

    def cache_pinned(self, dry_run: bool = False,
                     stop_check: Optional[Callable[[], bool]] = None,
                     progress_callback: Optional[Callable] = None,
                     bytes_progress_callback: Optional[Callable] = None,
                     max_workers: int = 1,
                     active_callback: Optional[Callable] = None) -> ActionResult:
        """Copy currently-pinned media from array to cache (missing files only).

        Resolves the pinned set via PinnedService, skips any files already on
        cache, and copies the rest from the array. The array file is then
        treated as in a normal run: hard links, symlinks and the backup setting
        decide what happens to it (_settle_pinned_original). Copied files are
        added to the exclude list and timestamps so the Unraid mover leaves them
        in place.

        ``affected_paths`` on the result are the cache paths that were newly
        cached — the runner uses this to write "Cached" activity entries.
        """
        pinned_cache_paths = self._get_pinned_cache_paths()
        if not pinned_cache_paths:
            return ActionResult(
                success=True,
                message="No pinned media to cache",
                affected_count=0,
            )

        # Filter to paths not already on cache
        missing: List[str] = []
        for cache_path in sorted(pinned_cache_paths):
            try:
                if os.path.exists(cache_path):
                    continue
            except OSError:
                continue
            missing.append(cache_path)

        # A file someone is watching stays where it is until playback stops,
        # as in a normal run: renaming it under the player isn't worth the risk.
        playing = self._playing_cache_paths() if missing else set()
        skipped_playing = [p for p in missing if p in playing]
        if skipped_playing:
            missing = [p for p in missing if p not in playing]
            for cache_path in skipped_playing:
                logging.info(f"Skipping pinned {os.path.basename(cache_path)}: it is playing")

        # Pre-resolve sources (prefer real file, fall back to .plexcached) and total
        # bytes, leaving out files a normal run wouldn't cache
        skipped: Dict[str, int] = {"while playing": len(skipped_playing)}
        sources: Dict[str, str] = {}
        total_bytes = 0
        to_cache: List[str] = []
        for cache_path in missing:
            array_path = self._cache_to_array_path(cache_path)
            candidate = None
            if array_path and os.path.exists(array_path):
                candidate = array_path
                reason = self._pinned_skip_reason(array_path)
                if reason:
                    skipped[reason] = skipped.get(reason, 0) + 1
                    continue
            elif array_path and os.path.exists(array_path + ".plexcached"):
                candidate = array_path + ".plexcached"
            to_cache.append(cache_path)
            if candidate:
                sources[cache_path] = candidate
                try:
                    total_bytes += os.path.getsize(candidate)
                except OSError:
                    pass
        missing = to_cache

        if not missing and not any(skipped.values()):
            return ActionResult(
                success=True,
                message="All pinned media already on cache",
                affected_count=0,
            )

        if dry_run or not missing:
            return ActionResult(
                success=True,
                message=self._cache_pinned_message(
                    "Would cache" if dry_run else "Cached", len(missing), skipped),
                affected_count=len(missing) if dry_run else 0,
            )

        original_inodes: Dict[str, int] = {}
        if bytes_progress_callback and total_bytes > 0:
            bytes_progress_callback(0, total_bytes)

        # --- Parallel path ---
        if max_workers > 1:
            aggregator = _ByteProgressAggregator(total_bytes, bytes_progress_callback) if total_bytes > 0 else None

            def _cache_worker(cache_path: str) -> Tuple[str, bool, Optional[str]]:
                try:
                    array_path = self._cache_to_array_path(cache_path)
                    if not array_path:
                        return (cache_path, False, f"{os.path.basename(cache_path)}: Unknown path mapping")

                    source = sources.get(cache_path)
                    if not source:
                        if os.path.exists(array_path):
                            source = array_path
                        elif os.path.exists(array_path + ".plexcached"):
                            source = array_path + ".plexcached"
                        else:
                            return (cache_path, False, f"{os.path.basename(cache_path)}: Not found on array")

                    worker_cb = aggregator.make_worker_callback() if aggregator else None
                    error = self._cache_one_pinned(cache_path, array_path, source, worker_cb, original_inodes)
                    if error:
                        return (cache_path, False, error)
                    return (cache_path, True, None)
                except (IOError, OSError) as e:
                    logging.exception(f"Error caching pinned {os.path.basename(cache_path)}: {e}")
                    return (cache_path, False, f"{os.path.basename(cache_path)}: {str(e)}")

            results = self._run_parallel(missing, _cache_worker, max_workers, stop_check, progress_callback, active_callback)
            successful_paths = [path for path, success, _ in results if success]
            errors = [err for _, success, err in results if not success and err]

            if successful_paths:
                self._batch_add_to_exclude(successful_paths)
                self._batch_add_to_timestamps(successful_paths, original_inodes)

            logging.info(f"cache_pinned complete: Cached {len(successful_paths)} file(s), {len(errors)} errors")
            return ActionResult(
                success=len(errors) == 0,
                message=self._cache_pinned_message("Cached", len(successful_paths), skipped),
                affected_count=len(successful_paths),
                errors=errors,
                affected_paths=successful_paths,
            )

        # --- Sequential path ---
        affected_paths: List[str] = []
        errors: List[str] = []
        bytes_copied_so_far = 0

        for i, cache_path in enumerate(missing):
            if stop_check and stop_check():
                break
            if progress_callback:
                progress_callback(i + 1, len(missing), os.path.basename(cache_path))

            array_path = self._cache_to_array_path(cache_path)
            if not array_path:
                errors.append(f"{os.path.basename(cache_path)}: Unknown path mapping")
                continue

            source = sources.get(cache_path)
            if not source:
                if os.path.exists(array_path):
                    source = array_path
                elif os.path.exists(array_path + ".plexcached"):
                    source = array_path + ".plexcached"
                else:
                    errors.append(f"{os.path.basename(cache_path)}: Not found on array")
                    continue

            try:
                src_size = os.path.getsize(source)
                logging.info(f"Caching pinned {os.path.basename(cache_path)} ({src_size / (1024**3):.2f} GB)...")

                if total_bytes > 0 and bytes_progress_callback:
                    base = bytes_copied_so_far
                    total = total_bytes
                    def _per_file_cb(copied: int, fsize: int, base=base, total=total):
                        bytes_progress_callback(base + copied, total)
                    error = self._cache_one_pinned(cache_path, array_path, source, _per_file_cb, original_inodes)
                else:
                    error = self._cache_one_pinned(cache_path, array_path, source, bytes_progress_callback, original_inodes)
                bytes_copied_so_far += src_size
                if error:
                    errors.append(error)
                    continue

                affected_paths.append(cache_path)
                logging.info(f"Cached pinned: {os.path.basename(cache_path)}")
            except (IOError, OSError) as e:
                logging.exception(f"Error caching pinned {os.path.basename(cache_path)}: {e}")
                errors.append(f"{os.path.basename(cache_path)}: {str(e)}")

        if affected_paths:
            self._batch_add_to_exclude(affected_paths)
            self._batch_add_to_timestamps(affected_paths, original_inodes)

        logging.info(f"cache_pinned complete: Cached {len(affected_paths)} file(s), {len(errors)} errors")
        return ActionResult(
            success=len(errors) == 0,
            message=self._cache_pinned_message("Cached", len(affected_paths), skipped),
            affected_count=len(affected_paths),
            errors=errors,
            affected_paths=affected_paths,
        )

    def _add_to_timestamps(self, cache_path: str):
        """Add a file to timestamps.json with current time"""
        import json
        from datetime import datetime

        timestamps = {}
        if self.timestamps_file.exists():
            try:
                with open(self.timestamps_file, 'r', encoding='utf-8') as f:
                    timestamps = json.load(f)
            except (json.JSONDecodeError, IOError):
                pass

        timestamps[cache_path] = datetime.now().isoformat()

        with open(self.timestamps_file, 'w', encoding='utf-8') as f:
            json.dump(timestamps, f, indent=2)

    def _batch_add_to_timestamps(self, paths: List[str], original_inodes: Optional[Dict[str, int]] = None):
        """Add multiple files to timestamps.json in one read-merge-write.

        ``original_inodes`` holds the inode of hard-linked originals, which the
        move back uses to link to the remaining copy instead of copying.
        """
        timestamps = {}
        if self.timestamps_file.exists():
            try:
                with open(self.timestamps_file, 'r', encoding='utf-8') as f:
                    timestamps = json.load(f)
            except (json.JSONDecodeError, IOError):
                pass

        now = datetime.now().isoformat()
        for path in paths:
            inode = (original_inodes or {}).get(path)
            timestamps[path] = now if inode is None else {
                "cached_at": now, "source": "unknown", "original_inode": inode}

        with open(self.timestamps_file, 'w', encoding='utf-8') as f:
            json.dump(timestamps, f, indent=2)

    def _batch_add_to_exclude(self, paths: List[str]):
        """Add multiple files to exclude list in one file open."""
        with open(self.exclude_file, 'a', encoding='utf-8') as f:
            for path in paths:
                host_path = self._translate_container_to_host_path(path)
                f.write(host_path + '\n')

    def clean_exclude(self, dry_run: bool = True) -> ActionResult:
        """Remove stale entries from exclude list"""
        cache_files = self.get_cache_files()
        exclude_files = self.get_exclude_files()
        stale = exclude_files - cache_files

        # Defense-in-depth: a pinned file whose physical copy temporarily
        # disappears (mid-move race, mount hiccup) should NOT be dropped
        # from the exclude list — the mover would then see it as cacheable
        # and could move it back to array before the next pinned run.
        pinned_cache_paths = self._get_pinned_cache_paths()
        if pinned_cache_paths:
            stale = stale - pinned_cache_paths

        if not stale:
            return ActionResult(success=True, message="No stale entries to clean")

        if dry_run:
            return ActionResult(
                success=True,
                message=f"Would remove {len(stale)} stale entries from exclude list",
                affected_count=len(stale)
            )

        try:
            # Drop only the stale entries; pinned ones filtered out above stay
            valid_entries = exclude_files - stale
            with open(self.exclude_file, 'w', encoding='utf-8') as f:
                for path in sorted(valid_entries):
                    # Translate container paths back to host paths for Unraid mover
                    host_path = self._translate_container_to_host_path(path)
                    f.write(host_path + '\n')

            return ActionResult(
                success=True,
                message=f"Removed {len(stale)} stale entries from exclude list",
                affected_count=len(stale)
            )
        except IOError as e:
            return ActionResult(
                success=False,
                message=f"Error writing to exclude file: {str(e)}",
                errors=[str(e)]
            )

    def clean_timestamps(self, dry_run: bool = True) -> ActionResult:
        """Remove stale entries from timestamps file"""
        cache_files = self.get_cache_files()
        timestamp_files = self.get_timestamp_files()
        stale = timestamp_files - cache_files

        # Same defense-in-depth as clean_exclude: pinned files keep their
        # timestamp entries even if transiently missing on disk.
        pinned_cache_paths = self._get_pinned_cache_paths()
        if pinned_cache_paths:
            stale = stale - pinned_cache_paths

        if not stale:
            return ActionResult(success=True, message="No stale entries to clean")

        if dry_run:
            return ActionResult(
                success=True,
                message=f"Would remove {len(stale)} stale entries from timestamps",
                affected_count=len(stale)
            )

        try:
            with open(self.timestamps_file, 'r', encoding='utf-8') as f:
                timestamps_data = json.load(f)

            for stale_path in stale:
                if stale_path in timestamps_data:
                    del timestamps_data[stale_path]

            with open(self.timestamps_file, 'w', encoding='utf-8') as f:
                json.dump(timestamps_data, f, indent=2)

            return ActionResult(
                success=True,
                message=f"Removed {len(stale)} stale entries from timestamps",
                affected_count=len(stale)
            )
        except (IOError, json.JSONDecodeError) as e:
            return ActionResult(
                success=False,
                message=f"Error updating timestamps file: {str(e)}",
                errors=[str(e)]
            )

    def _remove_exclude_entries(self, container_paths: Set[str]) -> int:
        """Drop the given entries from the exclude list in one atomic rewrite.

        Matches on the container-form path of each line, so host/container
        spelling does not matter. Every other line is kept verbatim and in
        order. Returns the number of lines removed.
        """
        if not container_paths or not self.exclude_file.exists():
            return 0
        with open(self.exclude_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        kept = [
            line for line in lines
            if not line.strip()
            or self._translate_host_to_container_path(line.strip()) not in container_paths
        ]
        removed = len(lines) - len(kept)
        if removed:
            tmp = self.exclude_file.with_name(self.exclude_file.name + ".tmp")
            with open(tmp, 'w', encoding='utf-8') as f:
                f.writelines(kept)
            os.replace(tmp, self.exclude_file)
        return removed

    def _remove_timestamp_entries(self, paths: Set[str]) -> int:
        """Drop the given keys from timestamps.json in one atomic rewrite."""
        if not paths or not self.timestamps_file.exists():
            return 0
        with open(self.timestamps_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        removed = 0
        for path in paths:
            if path in data:
                del data[path]
                removed += 1
        if removed:
            tmp = self.timestamps_file.with_name(self.timestamps_file.name + ".tmp")
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, self.timestamps_file)
        return removed

    @staticmethod
    def _is_gone(path: str) -> bool:
        """True only if the path verifiably doesn't exist.

        os.path.exists() also says False on I/O or permission errors.
        """
        try:
            os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except (OSError, ValueError):
            return False
        return False

    def _entries_in_live_cache_dirs(self, entries: Set[str], cache_files: Set[str]) -> Set[str]:
        """Return the entries whose own cache folder is in use and has files.

        An entry belongs to the most specific mapping containing it. Left out
        are entries of disabled or non-cacheable mappings, of folders without
        any scanned file (possibly an unmounted pool), and of no mapping.
        """
        active, _ = self._get_paths()
        mapped = [
            (m.get('cache_path') or '').rstrip('/\\')
            for m in self._load_settings().get('path_mappings', [])
        ]
        folders = sorted({d for d in [*active, *mapped] if d}, key=len, reverse=True)

        def folder_of(path: str) -> Optional[str]:
            return next((d for d in folders if path.startswith(d + os.sep)), None)

        live = {folder_of(f) for f in cache_files} & set(active)
        return {p for p in entries if folder_of(p) in live}

    def auto_heal_stale_entries(self, now: Optional[float] = None) -> Dict[str, int]:
        """Remove exclude/timestamp entries whose file has been gone for a while.

        Opt-in through the ``auto_heal_tracking`` setting. Called from the
        5-minute background refresh. Without it, stale entries
        (media deleted or replaced outside PlexCache) only disappear at the
        start of the next PlexCache run, so the dashboard shows tracking
        warnings for up to a day that nobody needs to act on. Dropping an
        entry for a file that does not exist is harmless: the mover cannot
        move a file that is not there.

        Safety rails, any of which makes this a no-op for the cycle:
        - the ``auto_heal_tracking`` setting is off;
        - a PlexCache run or maintenance action is in progress (files in flux);
        - a configured cache directory is missing, or the cache scan is empty
          (unmounted pool would make *everything* look stale);
        - more than AUTO_HEAL_MAX_STALE_RATIO of a file's entries are stale.
        An entry only counts as stale if its path verifiably doesn't exist;
        missing from the cache scan is not enough. Entries of a disabled mapping
        or an empty cache folder are left alone (_entries_in_live_cache_dirs).
        Pinned and released paths are never touched, nor are entries upgrade
        detection may still need (CacheService.get_possible_upgrades): it reads
        the old exclude and timestamp entries to carry them to the new file.
        Anything else is removed after AUTO_HEAL_GRACE_SECONDS of being stale.

        Returns ``{"exclude": n, "timestamps": m}`` — entries removed.
        """
        removed = {"exclude": 0, "timestamps": 0}
        now = time.monotonic() if now is None else now

        with self._auto_heal_lock:
            if not self._load_settings().get('auto_heal_tracking', False):
                self._auto_heal_first_seen = {"exclude": {}, "timestamps": {}}
                return removed

            try:
                from web.services import get_operation_runner, get_maintenance_runner
                if get_operation_runner().is_running or get_maintenance_runner().is_running:
                    # Files are being moved right now; whatever looks stale
                    # may be mid-flight. Start the grace period over.
                    self._auto_heal_first_seen = {"exclude": {}, "timestamps": {}}
                    return removed
            except Exception as e:
                logging.debug(f"Auto-heal: could not check runner state, skipping: {e}")
                return removed

            cache_dirs, _ = self._get_paths()
            if not cache_dirs or not all(os.path.isdir(d) for d in cache_dirs):
                logging.debug("Auto-heal: cache directory missing, skipping")
                return removed
            cache_files = self.get_cache_files()
            if not cache_files:
                logging.debug("Auto-heal: cache scan returned no files, skipping")
                return removed

            protected = self._get_pinned_cache_paths() | self.get_released_files()
            tracked = {
                kind: self._entries_in_live_cache_dirs(entries, cache_files)
                for kind, entries in (("exclude", self.get_exclude_files()),
                                      ("timestamps", self.get_timestamp_files()))
            }
            all_stale = {
                p for p in set().union(*tracked.values()) - cache_files - protected
                if self._is_gone(p)
            }

            try:
                from web.services.cache_service import get_cache_service
                possible_upgrades = get_cache_service().get_possible_upgrades(all_stale)
            except Exception as e:
                logging.warning(f"Auto-heal: could not check for pending upgrades, skipping: {e}")
                return removed

            due: Dict[str, Set[str]] = {}
            for kind, entries in tracked.items():
                stale = entries & all_stale
                if (len(stale) > self.AUTO_HEAL_GUARD_MIN
                        and len(stale) > len(entries) * self.AUTO_HEAL_MAX_STALE_RATIO):
                    logging.warning(
                        "Auto-heal: %d of %d %s entries are stale at once — "
                        "looks like a mount problem, not deletions. Leaving them "
                        "for the next run or a manual cleanup.",
                        len(stale), len(entries), kind,
                    )
                    self._auto_heal_first_seen[kind] = {}
                    continue
                previous = self._auto_heal_first_seen[kind]
                first_seen = {p: previous.get(p, now) for p in stale - possible_upgrades}
                self._auto_heal_first_seen[kind] = first_seen
                due[kind] = {
                    p for p, t in first_seen.items()
                    if now - t >= self.AUTO_HEAL_GRACE_SECONDS
                }

            started_at = datetime.now()
            errors: List[str] = []
            removed_paths: List[str] = []
            for kind, paths in due.items():
                if not paths:
                    continue
                try:
                    if kind == "exclude":
                        removed[kind] = self._remove_exclude_entries(paths)
                    else:
                        removed[kind] = self._remove_timestamp_entries(paths)
                    removed_paths.extend(sorted(paths))
                    for p in paths:
                        self._auto_heal_first_seen[kind].pop(p, None)
                except (IOError, OSError, json.JSONDecodeError) as e:
                    errors.append(f"{kind}: {e}")
                    logging.warning(f"Auto-heal: could not update {kind} entries: {e}")

        if removed["exclude"] or removed["timestamps"] or errors:
            logging.info(
                "[AUTO-HEAL] Removed %d stale exclude and %d stale timestamp entries "
                "(files no longer on cache)",
                removed["exclude"], removed["timestamps"],
            )
            self._record_auto_heal(started_at, removed, removed_paths, errors)
        return removed

    def _record_auto_heal(self, started_at: datetime, removed: Dict[str, int],
                          removed_paths: List[str], errors: List[str]) -> None:
        """Log an auto-heal pass in the maintenance history so it is visible."""
        try:
            import uuid
            from core.system_utils import format_duration
            from web.services import get_maintenance_history
            from web.services.maintenance_runner import (
                ACTION_HISTORY_LABELS, MaintenanceHistoryEntry,
            )
            completed_at = datetime.now()
            duration = (completed_at - started_at).total_seconds()
            total = removed["exclude"] + removed["timestamps"]
            get_maintenance_history().record(MaintenanceHistoryEntry(
                id=str(uuid.uuid4()),
                action_name="auto-heal-tracking",
                action_display=ACTION_HISTORY_LABELS.get("auto-heal-tracking", "Auto-Clean Tracking"),
                timestamp=started_at.isoformat(),
                completed_at=completed_at.isoformat(),
                duration_seconds=round(duration, 1),
                duration_display=format_duration(duration),
                file_count=total,
                affected_count=total,
                success=not errors,
                was_stopped=False,
                errors=errors[:20],
                error_count=len(errors),
                affected_files=[os.path.basename(p) for p in removed_paths[:25]],
                source="auto",
                message=(
                    f"Removed {removed['exclude']} stale exclude and "
                    f"{removed['timestamps']} stale timestamp entries"
                ),
            ))
        except Exception as e:
            logging.debug(f"Auto-heal: could not record history entry: {e}")

    def fix_file_timestamps(self, paths: List[str], dry_run: bool = True) -> ActionResult:
        """Fix invalid file timestamps by setting mtime to current time"""
        if not paths:
            return ActionResult(success=False, message="No paths provided")

        now = datetime.now()
        min_valid_date = datetime(2000, 1, 1)
        affected = 0
        errors = []

        for file_path in paths:
            if not os.path.exists(file_path):
                errors.append(f"{os.path.basename(file_path)}: File not found")
                continue

            try:
                stat_info = os.stat(file_path)
                file_time = datetime.fromtimestamp(stat_info.st_mtime)

                # Check if timestamp is invalid
                if file_time > now or file_time < min_valid_date:
                    if dry_run:
                        affected += 1
                    else:
                        # Set mtime to current time, preserve atime
                        os.utime(file_path, (stat_info.st_atime, now.timestamp()))
                        affected += 1
                else:
                    errors.append(f"{os.path.basename(file_path)}: Timestamp is valid")
            except OSError as e:
                errors.append(f"{os.path.basename(file_path)}: {str(e)}")

        action = "Would fix" if dry_run else "Fixed"
        return ActionResult(
            success=len(errors) == 0,
            message=f"{action} timestamps on {affected} file(s)",
            affected_count=affected,
            errors=errors
        )

    def resolve_duplicate(self, cache_path: str, keep: str, dry_run: bool = True) -> ActionResult:
        """Resolve a duplicate file - keep either cache or array copy"""
        has_dup, array_path = self._check_array_duplicate(cache_path)
        if not has_dup:
            return ActionResult(success=False, message="File is not a duplicate")

        if keep not in ("cache", "array"):
            return ActionResult(success=False, message="Invalid 'keep' option - must be 'cache' or 'array'")

        if dry_run:
            if keep == "cache":
                return ActionResult(
                    success=True,
                    message=f"Would delete array copy, keep cache copy",
                    affected_count=1
                )
            else:
                return ActionResult(
                    success=True,
                    message=f"Would delete cache copy, keep array copy",
                    affected_count=1
                )

        try:
            if keep == "cache":
                os.remove(array_path)
            else:
                os.remove(cache_path)
                # Also remove from exclude list and timestamps
                self._remove_from_exclude_file(cache_path)
                self._remove_from_timestamps(cache_path)

            return ActionResult(
                success=True,
                message=f"Resolved duplicate - kept {keep} copy",
                affected_count=1
            )
        except OSError as e:
            return ActionResult(
                success=False,
                message=f"Error resolving duplicate: {str(e)}",
                errors=[str(e)]
            )

    def _cleanup_empty_directories(self):
        """Remove empty directories from cache paths.

        Thin wrapper over the canonical `sweep_empty_folders()`.
        """
        settings = self._load_settings()
        if not settings.get('cleanup_empty_folders', True):
            return
        cache_dirs, _ = self._get_paths()
        sweep_empty_folders(cache_dirs, self._should_skip_directory)

    def _remove_from_exclude_file(self, cache_path: str):
        """Remove a path from the exclude file"""
        settings = self._load_settings()
        remove_from_exclude_file(self.exclude_file, cache_path, settings.get('path_mappings', []))

    def _remove_from_timestamps(self, cache_path: str):
        """Remove a path from the timestamps file"""
        remove_from_timestamps_file(self.timestamps_file, cache_path)


# Singleton instance
_maintenance_service: Optional[MaintenanceService] = None
_maintenance_service_lock = threading.Lock()


def get_maintenance_service() -> MaintenanceService:
    """Get or create the maintenance service singleton"""
    global _maintenance_service
    if _maintenance_service is None:
        with _maintenance_service_lock:
            if _maintenance_service is None:
                _maintenance_service = MaintenanceService()
    return _maintenance_service
