"""Leave out media versions whose file is gone but that Plex still lists (#268).

After Sonarr/Radarr replaces a file, Plex keeps listing the old path next to
the new one until its trash is emptied. A version is only left out when its
file is confirmed gone *and* another version of the same item is confirmed
present. If no version can be found, all of them are kept: that points to an
offline disk or a wrong path mapping, not to an upgrade.
"""

import logging
import os
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, TypeVar

from core.system_utils import get_array_direct_path

# Plex path -> True (file found), False (confirmed gone), None (can't tell)
VersionCheck = Callable[[str], Optional[bool]]

T = TypeVar("T")


def _field(mapping: Any, name: str, default: Any = None) -> Any:
    """Read a mapping field from a settings dict or a PathMapping."""
    if isinstance(mapping, dict):
        return mapping.get(name, default)
    return getattr(mapping, name, default)


def _on_disk(path: str) -> Optional[bool]:
    """Like os.path.exists(), but None when the answer can't be trusted."""
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return None


def make_version_check(path_mappings: Iterable[Any]) -> VersionCheck:
    """Build a check telling whether the file behind a Plex path still exists.

    Args:
        path_mappings: Settings dicts or PathMapping objects.

    Returns:
        A VersionCheck. It answers None for a path without an enabled mapping
        and for a library whose folder can't be reached.
    """
    roots = []
    for mapping in path_mappings or []:
        plex_root = (_field(mapping, "plex_path") or "").rstrip("/")
        real_root = (_field(mapping, "real_path") or "").rstrip("/")
        cache_root = (_field(mapping, "cache_path") or "").rstrip("/")
        if plex_root and real_root:
            roots.append((plex_root, real_root, cache_root, _field(mapping, "enabled", True)))
    # Longest prefix first, as in MultiPathModifier
    roots.sort(key=lambda r: len(r[0]), reverse=True)

    def check(plex_path: str) -> Optional[bool]:
        for plex_root, real_root, cache_root, enabled in roots:
            if not plex_path.startswith(plex_root + "/"):
                continue
            if not enabled:
                return None
            relative = plex_path[len(plex_root):]
            real_path = real_root + relative
            array_path = get_array_direct_path(real_path)
            candidates = [real_path, array_path]
            if cache_root:
                candidates.append(cache_root + relative)
            states = [_on_disk(p) for p in candidates]
            if True in states:
                return True
            if None in states or not os.path.isdir(real_root):
                return None
            # A backup without a reachable cache drive: the cached copy may
            # only be offline, so the version can't be called gone.
            if cache_root and not os.path.isdir(cache_root) and _on_disk(array_path + ".plexcached"):
                return None
            return False
        return None

    return check


def drop_deleted_versions(entries: List[T],
                          key_of: Callable[[T], Optional[str]],
                          path_of: Callable[[T], str],
                          version_exists: VersionCheck) -> List[T]:
    """Return entries without the versions whose file is gone.

    Args:
        entries: Fetched items, one per file.
        key_of: Returns an entry's Plex rating key (None = always kept).
        path_of: Returns an entry's Plex path.
        version_exists: See make_version_check(). Only asked about items
            that list more than one file.

    Returns:
        The remaining entries, in the same order.
    """
    paths_by_key: Dict[str, Set[str]] = {}
    for entry in entries:
        key = key_of(entry)
        if key:
            paths_by_key.setdefault(key, set()).add(path_of(entry))

    gone: Set[str] = set()
    for paths in paths_by_key.values():
        if len(paths) < 2:
            continue
        states = {path: version_exists(path) for path in paths}
        if True in states.values():
            gone.update(path for path, state in states.items() if state is False)

    if not gone:
        return entries

    logging.info(f"[FILTER] Ignored {len(gone)} deleted file(s) Plex still lists next to another version")
    for path in sorted(gone):
        logging.debug(f"  Deleted version: {path}")
    return [e for e in entries if not (key_of(e) and path_of(e) in gone)]


def existing_media(medias: List[Any], version_exists: Optional[VersionCheck]) -> List[Any]:
    """Return a Plex item's Media objects without those whose file is gone.

    A Media with several parts (cd1/cd2) counts as gone when any part is.
    """
    if version_exists is None or len(medias) < 2:
        return medias

    def state(media: Any) -> Optional[bool]:
        states = [version_exists(part.file) for part in (getattr(media, "parts", None) or [])
                  if getattr(part, "file", None)]
        if False in states:
            return False
        return True if states and None not in states else None

    states = [state(media) for media in medias]
    if True not in states:
        return medias
    return [media for media, s in zip(medias, states) if s is not False]
