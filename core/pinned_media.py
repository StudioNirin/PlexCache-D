"""Pinned media tracking and version resolution.

Users can pin a show, season, episode, or movie to the cache so it is always
kept cached and never evicted, regardless of OnDeck/Watchlist state or priority
scoring. Backing store is ``data/pinned_media.json``, keyed by Plex rating_key.

Divergence from OnDeck/Watchlist gathering
-------------------------------------------
``core/plex_api.py`` currently caches *every* Media version attached to an
OnDeck or Watchlist item (1080p + 4K + remux). That behavior was added
intentionally in commit 2d8a587 ("Add multi-version (4K) media caching
support") so Plex can serve any version to the active client.

Pinned media deliberately diverges from that: ``select_media_version()`` picks
exactly one Media per item based on a global user preference. The pinned
use case is "set it once, forget it" ambient playback (e.g. a show used as
background noise while falling asleep) — caching every version would double
or triple the cache footprint, which is almost never what the user wants.

If the user later asks for per-pin version overrides, extend the pin record
with an optional ``media_id`` field. The global rule remains the default.
"""

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # Windows dev machines; the app itself runs on Linux
    fcntl = None

from core.file_operations import JSONTracker
from core.media_versions import VersionCheck, existing_media

# Retry settings for transient local-Plex network errors during pin resolution.
# Runs inside the audit loop (every ~5 min), so short, bounded retries are
# preferable to letting a single transient timeout spam the error channel.
_PIN_FETCH_MAX_ATTEMPTS = 3
_PIN_FETCH_RETRY_WAIT = 2  # seconds between attempts


VALID_PIN_TYPES = {"show", "season", "episode", "movie"}

VALID_PREFERENCES = {"highest", "lowest", "1080p", "720p", "4k", "first"}

# Numeric rank for resolution comparison. Higher = better.
_RESOLUTION_RANK: Dict[str, int] = {
    "4k": 4,
    "1080": 3,
    "720": 2,
    "480": 1,
    "sd": 0,
}

# Maps user-facing exact-match preferences to normalized resolution keys.
_EXACT_PREFERENCE_MAP: Dict[str, str] = {
    "1080p": "1080",
    "720p": "720",
    "4k": "4k",
}


def _normalize_resolution(value: Any) -> str:
    """Normalize a Plex videoResolution string to our canonical key.

    Plex reports videoResolution as strings like "1080", "720", "4k", "sd".
    This helper also handles "1080p", "2160", and unknown values.
    """
    v = str(value or "").strip().lower().rstrip("p")
    if v in ("4k", "2160"):
        return "4k"
    if v in ("1080", "720", "480"):
        return v
    return "sd"


def _media_total_size(media: Any) -> int:
    """Return total byte size across all parts of a Media object."""
    total = 0
    for part in getattr(media, "parts", None) or []:
        total += getattr(part, "size", 0) or 0
    return total


def _media_sort_key(media: Any) -> tuple:
    """Sort key for Media objects: (resolution_rank, bitrate, total_size).

    Used to pick the "best" or "worst" version. Bitrate is the first
    tiebreaker (higher bitrate = higher quality at the same resolution),
    total file size is the second (remux files are larger than x265 at
    the same bitrate).
    """
    rank = _RESOLUTION_RANK.get(
        _normalize_resolution(getattr(media, "videoResolution", "")), 0
    )
    bitrate = getattr(media, "bitrate", 0) or 0
    return (rank, bitrate, _media_total_size(media))


def select_media_version(item: Any, preference: str = "highest",
                         version_exists: Optional[VersionCheck] = None) -> Any:
    """Pick exactly one Media object from a Plex item per the user preference.

    Args:
        item: A plexapi Video/Movie/Episode. Must expose ``.media`` list.
        preference: One of ``highest``, ``lowest``, ``1080p``, ``720p``,
            ``4k``, ``first``. Case-insensitive. Unknown values fall back
            to ``first`` with a warning.
        version_exists: When given, versions whose file is gone are left out
            as long as another one is there (see core/media_versions.py).

    Returns:
        The chosen Media object.

    Raises:
        ValueError: if the item has no media attached.
    """
    medias = list(getattr(item, "media", None) or [])
    if not medias:
        title = getattr(item, "title", "?")
        raise ValueError(f"Pinned item '{title}' has no media versions")

    medias = existing_media(medias, version_exists)
    if len(medias) == 1:
        return medias[0]

    pref = (preference or "highest").strip().lower()
    title = getattr(item, "title", "?")

    if pref == "first":
        return medias[0]

    if pref in _EXACT_PREFERENCE_MAP:
        target = _EXACT_PREFERENCE_MAP[pref]
        matches = [
            m for m in medias
            if _normalize_resolution(getattr(m, "videoResolution", "")) == target
        ]
        if matches:
            # Tiebreak: highest bitrate, then largest file
            chosen = sorted(matches, key=_media_sort_key, reverse=True)[0]
            return chosen
        # Exact-match miss — fall back to highest and log
        logging.info(
            f"Pinned '{title}': no {pref} version found among "
            f"{len(medias)} versions, falling back to highest"
        )
        pref = "highest"

    if pref in ("highest", "lowest"):
        reverse = pref == "highest"
        return sorted(medias, key=_media_sort_key, reverse=reverse)[0]

    logging.warning(
        f"Unknown pinned_preferred_resolution={preference!r}, using first media"
    )
    return medias[0]


def _extract_paths(media: Any) -> List[str]:
    """Return the part.file paths from a single Media object."""
    return [p.file for p in (getattr(media, "parts", None) or []) if getattr(p, "file", None)]


def _resolve_episodes(episodes: List[Any], preference: str,
                      version_exists: Optional[VersionCheck] = None) -> List[str]:
    """Run select_media_version over a list of episodes and collect file paths.

    Skips (with a warning) any episode that has no media attached.
    """
    paths: List[str] = []
    for ep in episodes:
        try:
            media = select_media_version(ep, preference, version_exists)
        except ValueError as e:
            logging.warning(
                f"Skipping pinned episode '{getattr(ep, 'title', '?')}': {e}"
            )
            continue
        paths.extend(_extract_paths(media))
    return paths


def _resolve_item_to_paths(item: Any, pin_type: str, preference: str,
                           version_exists: Optional[VersionCheck] = None) -> List[str]:
    """Walk a Plex item of the given scope and return all file paths to cache.

    Args:
        item: plexapi object (Movie, Show, Season, or Episode).
        pin_type: One of ``movie``, ``show``, ``season``, ``episode``.
        preference: Value from ``pinned_preferred_resolution``.
        version_exists: Passed to select_media_version().

    Returns:
        A list of plex-form file paths (strings). Empty list if nothing resolves.
    """
    if pin_type in ("movie", "episode"):
        media = select_media_version(item, preference, version_exists)
        return _extract_paths(media)

    if pin_type == "season":
        try:
            episodes = list(item.episodes())
        except Exception as e:
            logging.warning(
                f"Failed to enumerate episodes for pinned season "
                f"'{getattr(item, 'title', '?')}': {e}"
            )
            return []
        return _resolve_episodes(episodes, preference, version_exists)

    if pin_type == "show":
        paths: List[str] = []
        try:
            seasons = list(item.seasons())
        except Exception as e:
            logging.warning(
                f"Failed to enumerate seasons for pinned show "
                f"'{getattr(item, 'title', '?')}': {e}"
            )
            return []
        for season in seasons:
            try:
                episodes = list(season.episodes())
            except Exception as e:
                logging.warning(
                    f"Failed to enumerate episodes for season "
                    f"'{getattr(season, 'title', '?')}': {e}"
                )
                continue
            paths.extend(_resolve_episodes(episodes, preference, version_exists))
        return paths

    raise ValueError(f"Unknown pin_type: {pin_type!r}")


def resolve_pins_to_paths(
    plex_server: Any,
    tracker: "PinnedMediaTracker",
    preference: str = "highest",
    prune: bool = False,
    version_exists: Optional[VersionCheck] = None,
) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    """Resolve every pin in the tracker to its file paths.

    Orphan handling: pins whose ``rating_key`` is no longer reachable in Plex
    (item deleted, library removed) are reported in the ``orphaned`` list, and
    removed from the tracker only when ``prune`` is True.

    Args:
        plex_server: A connected plexapi ``PlexServer`` instance. Lazily
            references plexapi so unit tests can pass a mock.
        tracker: The ``PinnedMediaTracker`` instance.
        preference: Value from ``pinned_preferred_resolution``.
        prune: Whether to delete unresolvable pins from the tracker. Defaults
            to False so read-only callers never mutate user state: this
            resolver runs on plain page renders (Cached Files, Recently Added,
            the dashboard widget), and a rating_key can be transiently absent —
            the window Sonarr/Radarr's "Empty Trash after every scan" opens
            mid-upgrade — which would silently and permanently drop the pin.
            Pass True only from the CLI/scheduled run, where the removal is
            logged and reported.
        version_exists: Leaves out versions whose file is gone, so a pin
            follows an upgrade before Plex empties its trash. Every caller
            that compares pinned paths should pass it, or they can disagree
            on which file is pinned.

    Returns:
        ``(resolved, orphaned)`` where:

        - ``resolved`` is a list of ``(plex_file_path, rating_key, pin_type)``
          tuples. Paths are still in Plex form — the caller is responsible for
          running them through the path modifier to get real paths.
        - ``orphaned`` is a list of rating_key strings that could not be
          resolved (removed from the tracker only when ``prune`` is True).
    """
    # Lazy import so tests that don't need plexapi can still import this module.
    # Fall back to Exception when plexapi is missing OR when it's been mocked
    # as a MagicMock in test environments (where attribute access returns a
    # MagicMock *instance*, which `except` cannot catch).
    try:
        from plexapi.exceptions import NotFound as _NotFound
        if not (isinstance(_NotFound, type) and issubclass(_NotFound, BaseException)):
            _NotFound = Exception
    except ImportError:
        _NotFound = Exception
    NotFound = _NotFound

    try:
        import requests as _requests
        _Timeout = _requests.Timeout
        _ConnectionError = _requests.ConnectionError
    except ImportError:
        _Timeout = _ConnectionError = Exception
    TransientNetError = (_Timeout, _ConnectionError)

    resolved: List[Tuple[str, str, str]] = []
    orphaned: List[str] = []

    for pin in tracker.list_pins():
        rk = pin["rating_key"]
        pin_type = pin["type"]
        title = pin.get("title", rk)

        item = None
        last_transient_err: Optional[Exception] = None
        for attempt in range(_PIN_FETCH_MAX_ATTEMPTS):
            try:
                # plexapi.fetchItem accepts int or str rating_key
                item = plex_server.fetchItem(int(rk))
                break
            except TransientNetError as e:
                # Check network errors BEFORE NotFound — some test environments
                # fall NotFound back to `Exception`, which would otherwise swallow
                # requests.Timeout/ConnectionError and mark the pin as orphaned.
                last_transient_err = e
                if attempt < _PIN_FETCH_MAX_ATTEMPTS - 1:
                    logging.warning(
                        f"Pinned item fetch attempt {attempt + 1}/{_PIN_FETCH_MAX_ATTEMPTS} "
                        f"timed out for '{title}' (rating_key={rk}): {e}. "
                        f"Retrying in {_PIN_FETCH_RETRY_WAIT}s..."
                    )
                    time.sleep(_PIN_FETCH_RETRY_WAIT)
            except (NotFound, ValueError) as e:
                if prune:
                    logging.warning(
                        f"Pinned item no longer in Plex: '{title}' "
                        f"(rating_key={rk}) — removing pin. ({type(e).__name__}: {e})"
                    )
                    tracker.remove_pin(rk)
                else:
                    logging.debug(
                        f"Pinned item not resolvable right now: '{title}' "
                        f"(rating_key={rk}) — leaving pin in place. "
                        f"({type(e).__name__}: {e})"
                    )
                orphaned.append(rk)
                item = None
                last_transient_err = None
                break
            except Exception as e:
                # Non-retriable error (e.g. malformed response, unexpected exception)
                logging.error(
                    f"Failed to fetch pinned item '{title}' (rating_key={rk}): "
                    f"{type(e).__name__}: {e}. Leaving pin in place."
                )
                last_transient_err = None
                break

        if item is None:
            if last_transient_err is not None:
                # Don't remove the pin — server might be back up next audit cycle.
                logging.error(
                    f"Failed to fetch pinned item '{title}' (rating_key={rk}) "
                    f"after {_PIN_FETCH_MAX_ATTEMPTS} attempts: "
                    f"{type(last_transient_err).__name__}: {last_transient_err}. "
                    f"Leaving pin in place."
                )
            continue

        try:
            paths = _resolve_item_to_paths(item, pin_type, preference, version_exists)
        except Exception as e:
            logging.error(
                f"Failed to resolve pinned {pin_type} '{title}' "
                f"(rating_key={rk}): {type(e).__name__}: {e}"
            )
            continue

        if not paths:
            logging.warning(
                f"Pinned {pin_type} '{title}' (rating_key={rk}) resolved to 0 files"
            )
            continue

        for p in paths:
            resolved.append((p, rk, pin_type))
        logging.info(
            f"Pinned {pin_type} '{title}': resolved to {len(paths)} file(s) "
            f"per preferred_resolution={preference}"
        )

    return resolved, orphaned


class PinnedMediaTracker(JSONTracker):
    """Tracks user-pinned media items keyed by Plex rating_key.

    Unlike other ``JSONTracker`` subclasses (OnDeck, Watchlist) which key
    ``_data`` by file path, this tracker keys by ``rating_key`` because pins
    identify items at the Plex metadata level, not the filesystem level. A
    single rating_key can resolve to many paths (a show → many episodes) and
    to different paths over time (quality upgrades).

    The path-keyed base methods (``get_entry``, ``remove_entry``,
    ``mark_cached``, ``mark_uncached``, ``get_cached_entries``,
    ``cleanup_stale_entries``) are disabled to avoid accidental misuse.
    Callers should use the explicit rating-key API:
    ``add_pin``, ``remove_pin``, ``get_pin``, ``list_pins``, ``is_pinned``.

    Entry shape::

        {
          "rating_key": "12345",
          "type": "show",         # show | season | episode | movie
          "title": "The Office",
          "added_at": "2026-04-11T...",
          "added_by": "web",      # web | cli
        }
    """

    def __init__(self, tracker_file: str):
        self._file_signature: Optional[Tuple[int, int, int]] = None
        super().__init__(tracker_file, "pinned_media")

    # ------------------------------------------------------------------
    # Keeping in step with the file
    #
    # The web app keeps one tracker for its whole life, while the CLI
    # (--pin, --unpin) and every run create their own and write the same
    # file. So reads reread the file when it has changed, and changes
    # reread it under a cross-process lock before saving, so one process
    # never writes back a stale copy over another's pins.
    # ------------------------------------------------------------------

    def _load(self) -> None:
        signature = self._stat_signature()
        super()._load()
        self._file_signature = signature

    def _save(self) -> None:
        super()._save()
        self._file_signature = self._stat_signature()

    def _stat_signature(self) -> Optional[Tuple[int, int, int]]:
        """mtime, size and inode of the file, or None if it doesn't exist.

        Saves replace the file, so the inode changes on every save even
        when mtime and size come out the same.
        """
        try:
            st = os.stat(self.tracker_file)
        except FileNotFoundError:
            return None
        except OSError:
            return self._file_signature
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    # Filesystems keep coarse timestamps and reuse inodes, so two same-size
    # saves within one tick can look identical. A file this recently
    # changed is reread rather than trusted (git's "racy clean" rule).
    _RACY_SECONDS = 2.0

    def _refresh(self, force: bool = False) -> None:
        """Reread the file if it changed since we last read or wrote it.

        Caller holds ``self._lock``. If the file can't be read, the pins
        already loaded are kept rather than emptied.
        """
        signature = self._stat_signature()
        if (not force and signature == self._file_signature
                and (signature is None
                     or time.time() - signature[0] / 1e9 >= self._RACY_SECONDS)):
            return
        if signature is None:
            data: Dict[str, dict] = {}
        else:
            try:
                with open(self.tracker_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, ValueError) as e:
                logging.warning(
                    f"Could not reread pinned_media file, keeping the pins already loaded: "
                    f"{type(e).__name__}: {e}"
                )
                return
            if not isinstance(data, dict):
                logging.warning("pinned_media file is not a JSON object, keeping the pins already loaded")
                return
        if data != self._data:
            logging.debug(f"Reloaded {len(data)} pinned_media entries changed by another process")
        self._data = data
        self._file_signature = signature

    @contextmanager
    def _file_lock(self):
        """Exclusive lock shared with other processes writing the pin file."""
        handle = None
        if fcntl is not None:
            lock_path = self.tracker_file + ".lock"
            try:
                handle = open(lock_path, 'a')
                fcntl.flock(handle, fcntl.LOCK_EX)
            except OSError as e:
                logging.debug(f"Could not lock {lock_path}, changing pins without it: {e}")
                if handle is not None:
                    handle.close()
                    handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                except OSError:
                    pass
                handle.close()

    # ------------------------------------------------------------------
    # Public API — all operations are keyed by rating_key (str)
    # ------------------------------------------------------------------

    def add_pin(
        self,
        rating_key: str,
        pin_type: str,
        title: str,
        added_by: str = "web",
    ) -> bool:
        """Add a pin. Idempotent: returns False if the key was already pinned.

        Args:
            rating_key: Plex rating_key (stringified).
            pin_type: One of ``show``, ``season``, ``episode``, ``movie``.
            title: Human-readable title for display (can include scope suffix
                like "The Office — S3" for season pins).
            added_by: ``web`` or ``cli``.

        Returns:
            True if the pin was newly added, False if it already existed.
        """
        if pin_type not in VALID_PIN_TYPES:
            raise ValueError(
                f"Invalid pin type {pin_type!r}; must be one of {sorted(VALID_PIN_TYPES)}"
            )
        key = str(rating_key)
        with self._lock, self._file_lock():
            self._refresh(force=True)
            if key in self._data:
                return False
            self._data[key] = {
                "rating_key": key,
                "type": pin_type,
                "title": title,
                "added_at": datetime.now().isoformat(),
                "added_by": added_by,
            }
            self._save()
            logging.info(f"Pinned {pin_type}: {title} (rating_key={key})")
            return True

    def remove_pin(self, rating_key: str) -> bool:
        """Remove a pin. Returns True if removed, False if it wasn't pinned."""
        key = str(rating_key)
        with self._lock, self._file_lock():
            self._refresh(force=True)
            if key not in self._data:
                return False
            entry = self._data.pop(key)
            self._save()
            logging.info(
                f"Unpinned {entry.get('type', '?')}: "
                f"{entry.get('title', '?')} (rating_key={key})"
            )
            return True

    def get_pin(self, rating_key: str) -> Optional[Dict[str, Any]]:
        """Return a copy of the pin entry, or None."""
        key = str(rating_key)
        with self._lock:
            self._refresh()
            entry = self._data.get(key)
            return dict(entry) if entry else None

    def is_pinned(self, rating_key: str) -> bool:
        """Fast O(1) membership check."""
        with self._lock:
            self._refresh()
            return str(rating_key) in self._data

    def list_pins(self) -> List[Dict[str, Any]]:
        """Return all pins as copies, sorted by added_at ascending."""
        with self._lock:
            self._refresh()
            entries = [dict(e) for e in self._data.values()]
        entries.sort(key=lambda e: e.get("added_at", ""))
        return entries

    def pinned_rating_keys(self) -> set:
        """Return the set of all pinned rating_keys as strings."""
        with self._lock:
            self._refresh()
            return set(self._data.keys())

    # ------------------------------------------------------------------
    # Disabled path-keyed base methods — prevents accidental misuse
    # ------------------------------------------------------------------

    def get_entry(self, file_path: str):
        raise NotImplementedError(
            "PinnedMediaTracker is keyed by rating_key, not file path. "
            "Use get_pin(rating_key)."
        )

    def remove_entry(self, file_path: str):
        raise NotImplementedError(
            "PinnedMediaTracker is keyed by rating_key, not file path. "
            "Use remove_pin(rating_key)."
        )

    def mark_cached(self, file_path: str, source: str, cached_at: Optional[str] = None):
        raise NotImplementedError(
            "PinnedMediaTracker does not track cache state per file — "
            "pins are abstract metadata identifiers."
        )

    def mark_uncached(self, file_path: str):
        raise NotImplementedError(
            "PinnedMediaTracker does not track cache state per file."
        )

    def get_cached_entries(self):
        raise NotImplementedError(
            "PinnedMediaTracker does not track cache state per file."
        )

    def cleanup_stale_entries(self, max_days_since_seen: int = 7) -> int:
        raise NotImplementedError(
            "PinnedMediaTracker cleanup is orphan-based (rating_key no longer "
            "resolvable in Plex), not time-based. Use remove_pin() from the "
            "gather-phase orphan check."
        )


# ---------------------------------------------------------------------------
# Budget math — shared by the web service and the CLI so the two can't drift
# on what counts as "over budget". All functions below are pure (no web or
# filesystem coupling beyond ``sum_pinned_bytes_on_disk``, which is the one
# unavoidable stat-the-file operation).
# ---------------------------------------------------------------------------


def resolve_size_setting(value: Any, disk_total_bytes: int) -> int:
    """Resolve a settings size value to bytes.

    Accepts either a byte-quantity string ("10GB", "500MB") parsed via
    ``core.system_utils.parse_size_bytes`` or a percentage string ("50%")
    resolved against ``disk_total_bytes``. Returns 0 on any parse failure,
    empty input, or percent-without-disk-size — matches the soft-fail
    behavior the budget guard has always relied on.
    """
    from core.system_utils import parse_size_bytes
    if value is None:
        return 0
    s = str(value).strip()
    if not s or s in ("0", "N/A", "none", "None"):
        return 0
    if s.endswith("%"):
        try:
            percent = float(s.rstrip("%"))
        except ValueError:
            return 0
        if disk_total_bytes <= 0 or percent <= 0:
            return 0
        return int(disk_total_bytes * percent / 100)
    return parse_size_bytes(s) or 0


def get_active_cache_total_bytes(settings: Dict[str, Any]) -> int:
    """Return the total size in bytes of the first enabled cache mapping.

    Used to resolve percent-based ``cache_limit`` / ``min_free_space`` values.
    Returns 0 if no active cache mapping has a probeable size, which degrades
    percent values to 0 (disabling the budget guard). Soft-fail by design —
    the budget is an optional safety net, not a hard invariant.

    Honours the ``cache_drive_size`` override, which exists because ZFS reports
    a dataset's size rather than the pool's. Without it a percent-based budget
    here resolves against a different total than the engine uses.
    """
    from core.system_utils import get_disk_usage, parse_size_bytes

    override = parse_size_bytes(settings.get("cache_drive_size", "")) or 0
    mappings = settings.get("path_mappings", [])
    if not isinstance(mappings, list):
        return 0
    for m in mappings:
        if not isinstance(m, dict):
            continue
        if m.get("enabled") is False:
            continue
        cache_path = m.get("cache_path")
        if not cache_path:
            continue
        try:
            disk = get_disk_usage(cache_path, override)
            if disk and getattr(disk, "total", 0) > 0:
                return int(disk.total)
        except Exception:
            continue
    return 0


def parse_budget_from_settings(settings: Dict[str, Any]) -> Dict[str, int]:
    """Return the parsed cache budget (all values in bytes).

    Handles both byte-quantity strings and percentages. Percent values are
    resolved against the active cache drive's total size.
    """
    cache_limit = settings.get("cache_limit", "")
    min_free_space = settings.get("min_free_space", "")
    quota = settings.get("plexcache_quota", "")
    disk_total = get_active_cache_total_bytes(settings)
    return {
        "cache_limit_bytes": resolve_size_setting(cache_limit, disk_total),
        "min_free_space_bytes": resolve_size_setting(min_free_space, disk_total),
        "plexcache_quota_bytes": resolve_size_setting(quota, disk_total),
    }


def estimate_item_size(item: Any, pin_type: str, preference: str) -> int:
    """Compute total byte size for a Plex item under the preferred resolution.

    Walks Plex metadata only — no filesystem access. Used by
    ``estimate_item_bytes`` and by the web search UI to label rows with sizes.
    """
    def _single_size(it):
        try:
            media = select_media_version(it, preference)
            return _media_total_size(media)
        except Exception:
            return 0

    try:
        if pin_type in ("movie", "episode"):
            return _single_size(item)
        if pin_type == "season":
            return sum(_single_size(ep) for ep in item.episodes())
        if pin_type == "show":
            total = 0
            for season in item.seasons():
                for ep in season.episodes():
                    total += _single_size(ep)
            return total
    except Exception:
        pass
    return 0


def estimate_item_bytes(
    plex_server: Any,
    rating_key: str,
    pin_type: str,
    preference: str,
) -> int:
    """Best-effort size estimate for an item about to be pinned.

    Returns 0 on any Plex fetch failure so a missing item never hard-blocks
    the budget check — callers treat 0 as "can't estimate, let it through".
    """
    if plex_server is None or not rating_key:
        return 0
    try:
        item = plex_server.fetchItem(int(rating_key))
    except Exception:
        return 0
    return estimate_item_size(item, pin_type or "movie", preference)


def sum_pinned_bytes_on_disk(cache_paths: Iterable[str]) -> int:
    """Sum the byte size of every cache_path that currently exists on disk.

    Missing / unreachable paths are skipped silently. Kept here (rather than
    inside ``PinnedService``) so the CLI can compute current pinned usage
    without importing the web stack.
    """
    total = 0
    for p in cache_paths:
        if not p:
            continue
        try:
            if os.path.exists(p):
                total += os.path.getsize(p)
        except OSError:
            continue
    return total


def compute_budget_state(
    cache_limit_bytes: int,
    min_free_space_bytes: int,
    current_pinned_bytes: int,
    additional_bytes: int = 0,
    plexcache_quota_bytes: int = 0,
) -> Dict[str, Any]:
    """Compute the pinned-bytes budget state — pure math, no side effects.

    Two possible ceilings, and the tighter one wins:

    * ``plexcache_quota`` bounds what PlexCache may hold. It is the natural
      ceiling here, because ``current_pinned_bytes`` is also a count of
      PlexCache-managed files. Comparing pinned bytes against a whole-drive
      limit measures one thing against a denominator that includes everything
      else on the drive.
    * ``cache_limit - min_free_space`` is that whole-drive ceiling. Kept as the
      fallback so an install that sets only those two keeps today's guard.

    When neither is set the budget is disabled, and ``over_budget`` and
    ``would_exceed`` are always False — the guard never hard-blocks without an
    explicit limit.
    """
    ceilings = []
    if plexcache_quota_bytes > 0:
        ceilings.append(plexcache_quota_bytes)
    if cache_limit_bytes > 0:
        ceilings.append(max(0, cache_limit_bytes - min_free_space_bytes))

    effective_budget = min(ceilings) if ceilings else 0
    over_budget = bool(effective_budget) and current_pinned_bytes > effective_budget
    would_exceed = bool(effective_budget) and (current_pinned_bytes + additional_bytes) > effective_budget
    return {
        "total_pinned_bytes": current_pinned_bytes,
        "budget_bytes": cache_limit_bytes,
        "quota_bytes": plexcache_quota_bytes,
        "effective_budget_bytes": effective_budget,
        "headroom_bytes": min_free_space_bytes,
        "additional_bytes": additional_bytes,
        "over_budget": over_budget,
        "would_exceed": would_exceed,
    }


def plex_to_cache_path(plex_path: str, path_mappings: List[Dict[str, Any]]) -> Optional[str]:
    """Translate a Plex-form path to its cache-form path via prefix swap.

    Returns None if no enabled mapping matches. Mirrors the existing
    ``PinnedService._plex_to_cache`` semantics so the CLI and web paths
    produce identical results.
    """
    if not plex_path:
        return None
    for mapping in path_mappings or []:
        if not isinstance(mapping, dict):
            continue
        if not mapping.get("enabled", True):
            continue
        plex_prefix = (mapping.get("plex_path") or "").rstrip("/")
        cache_prefix = (mapping.get("cache_path") or "").rstrip("/")
        if plex_prefix and cache_prefix and plex_path.startswith(plex_prefix):
            return cache_prefix + plex_path[len(plex_prefix):]
    return None
