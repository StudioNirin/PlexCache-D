"""Versions whose file is gone are ignored while Plex still lists them (#268).

After Sonarr/Radarr replaces a file, Plex lists the old and the new path for
the same item until its trash is emptied. The old path caused a "not found on
disk" warning, hid the upgrade from upgrade detection, and could be picked as
the file a pin protects.
"""

import os
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

for _mod_name in ['plexapi', 'plexapi.server', 'plexapi.video', 'plexapi.myplex', 'requests']:
    sys.modules.setdefault(_mod_name, MagicMock())

from core.app import PlexCacheApp  # noqa: E402
from core.config import PathMapping  # noqa: E402
from core.file_operations import MultiPathModifier, OnDeckTracker  # noqa: E402
from core.pinned_media import resolve_pins_to_paths, select_media_version  # noqa: E402
from core.plex_api import OnDeckItem  # noqa: E402

OLD = "/data/tv/Show/S01E01.720p.mkv"
NEW = "/data/tv/Show/S01E01.1080p.mkv"


class Library:
    """A library on disk with a real folder and a cache folder."""

    def __init__(self, root):
        self.real = root / "array" / "tv"
        self.cache = root / "cache" / "tv"
        for folder in (self.real, self.cache):
            (folder / "Show").mkdir(parents=True)

    @property
    def mapping(self):
        return PathMapping(name="TV", plex_path="/data/tv/", real_path=f"{self.real.as_posix()}/",
                           cache_path=f"{self.cache.as_posix()}/")

    def path(self, plex_path, where="real"):
        return getattr(self, where).as_posix() + plex_path[len("/data/tv"):]

    def create(self, plex_path, where="real", suffix=""):
        with open(self.path(plex_path, where) + suffix, "w") as f:
            f.write("x")


@pytest.fixture
def library(tmp_path):
    return Library(tmp_path)


def _check(library):
    from core.media_versions import make_version_check
    return make_version_check([library.mapping])


def _media(path, resolution="1080", bitrate=1000):
    return SimpleNamespace(videoResolution=resolution, bitrate=bitrate,
                           parts=[SimpleNamespace(file=path, size=bitrate)])


class TestVersionCheck:

    @pytest.mark.parametrize("where", ["real", "cache"])
    def test_found_in_either_place(self, library, where):
        library.create(NEW, where)
        assert _check(library)(NEW) is True

    def test_missing_file_is_gone(self, library):
        assert _check(library)(OLD) is False

    def test_leftover_backup_does_not_bring_it_back(self, library):
        """Sonarr deletes the cached file; its .plexcached stays on the array."""
        library.create(OLD, suffix=".plexcached")
        assert _check(library)(OLD) is False

    def test_backup_with_cache_drive_offline_is_unknown(self, library):
        library.create(OLD, suffix=".plexcached")
        shutil.rmtree(library.cache)
        assert _check(library)(OLD) is None

    def test_unreachable_library_is_unknown(self, library):
        shutil.rmtree(library.real)
        assert _check(library)(OLD) is None

    def test_unreadable_path_is_unknown(self, library):
        with patch("core.media_versions.os.stat", side_effect=PermissionError):
            assert _check(library)(OLD) is None

    def test_unmapped_and_disabled_paths_are_unknown(self, library):
        from core.media_versions import make_version_check
        assert _check(library)("/data/tv-4k/Show/x.mkv") is None
        mapping = library.mapping
        mapping.enabled = False
        assert make_version_check([mapping])(OLD) is None

    def test_accepts_settings_dicts(self, library):
        from core.media_versions import make_version_check
        library.create(NEW)
        check = make_version_check([{"plex_path": "/data/tv", "real_path": library.real.as_posix(),
                                     "cache_path": None}])
        assert (check(NEW), check(OLD)) == (True, False)


class TestDropDeletedVersions:

    def _drop(self, library, entries):
        from core.media_versions import drop_deleted_versions
        return drop_deleted_versions(entries, lambda e: e[0], lambda e: e[1], _check(library))

    def test_deleted_version_dropped_for_every_user(self, library):
        library.create(NEW)
        entries = [("1", OLD, "anna"), ("1", NEW, "anna"), ("1", OLD, "bob"), ("1", NEW, "bob")]
        assert self._drop(library, entries) == [("1", NEW, "anna"), ("1", NEW, "bob")]

    def test_real_multi_version_item_kept(self, library):
        library.create(OLD)
        library.create(NEW)
        entries = [("1", OLD), ("1", NEW)]
        assert self._drop(library, entries) == entries

    def test_all_kept_when_none_is_found(self, library):
        entries = [("1", OLD), ("1", NEW)]
        assert self._drop(library, entries) == entries

    def test_single_missing_file_kept(self, library):
        """Different items, or no rating key: nothing says one replaced the other."""
        library.create(NEW)
        entries = [("1", OLD), ("2", NEW), (None, OLD)]
        assert self._drop(library, entries) == entries


class _StopRun(Exception):
    pass


class TestRun:

    def _app(self, library, tmp_path):
        app = object.__new__(PlexCacheApp)
        app.config_manager = MagicMock()
        app.config_manager.cache.auto_transfer_upgrades = True
        app.config_manager.cache.watchlist_retention_days = 0
        app.config_manager.cache.remote_watchlist_toggle = True
        app.config_manager.cache.cache_associated_files = "none"
        app.config_manager.plex.per_user_watchlist_days = {}
        app.config_manager.plex.users = []
        app.plex_manager = MagicMock()
        app.jellyfin_manager = None
        app.watchlist_tracker = MagicMock()
        app.ondeck_tracker = OnDeckTracker(str(tmp_path / "ondeck.json"))
        app.file_path_modifier = MultiPathModifier([library.mapping])
        app._process_pinned_media = MagicMock()
        app._transfer_upgrade_tracking = MagicMock()
        app._stop_requested = False
        app.media_info_map = {}
        app.sibling_map = {}
        app.files_to_skip = []
        return app

    def _ondeck_run(self, app, paths):
        """Run _process_media() up to the end of upgrade detection."""
        app.plex_manager.get_on_deck_media.return_value = [
            OnDeckItem(file_path=p, username="anna", rating_key="1", is_current_ondeck=True) for p in paths]
        detect = app._detect_and_transfer_upgrades

        def detect_then_stop(*args):
            detect(*args)
            raise _StopRun

        with patch.object(app, "_detect_and_transfer_upgrades", detect_then_stop), pytest.raises(_StopRun):
            app._process_media()

    def test_upgrade_detected_before_plex_empties_trash(self, library, tmp_path):
        app = self._app(library, tmp_path)
        library.create(OLD)
        self._ondeck_run(app, [OLD])
        os.remove(library.path(OLD))
        library.create(NEW)

        self._ondeck_run(app, [OLD, NEW])

        app._transfer_upgrade_tracking.assert_called_once()
        assert app._transfer_upgrade_tracking.call_args[0][:2] == (library.path(OLD), library.path(NEW))
        assert app.ondeck_tracker._seen_this_run == {library.path(NEW)}

    def test_added_version_is_not_an_upgrade(self, library, tmp_path):
        app = self._app(library, tmp_path)
        library.create(OLD)
        self._ondeck_run(app, [OLD])
        library.create(NEW)

        self._ondeck_run(app, [OLD, NEW])

        app._transfer_upgrade_tracking.assert_not_called()

    @pytest.mark.parametrize("source", ["local", "rss"])
    def test_watchlist_ignores_deleted_version(self, library, tmp_path, source):
        app = self._app(library, tmp_path)
        library.create(NEW)
        items = [(p, "anna", None, None, "1", "movie") for p in (OLD, NEW)]
        app.plex_manager.get_watchlist_media.side_effect = (
            [items, []] if source == "local" else [[], items])

        result = app._process_watchlist()

        assert library.path(NEW) in result
        assert library.path(OLD) not in result
        assert [c.args[0] for c in app.watchlist_tracker.update_entry.call_args_list] == [NEW]


class TestPins:

    @pytest.mark.parametrize("preference", ["highest", "lowest", "first", "720p"])
    def test_pin_follows_the_file_that_exists(self, library, preference):
        library.create(NEW)
        item = SimpleNamespace(title="E1", media=[_media(OLD, "720"), _media(NEW)])
        plex, tracker = MagicMock(), MagicMock()
        plex.fetchItem.return_value = item
        tracker.list_pins.return_value = [{"rating_key": "1", "type": "episode", "title": "E1"}]

        resolved, _ = resolve_pins_to_paths(plex, tracker, preference, version_exists=_check(library))

        assert [path for path, _, _ in resolved] == [NEW]

    def test_preference_still_decides_between_existing_versions(self, library):
        library.create(OLD)
        library.create(NEW)
        item = SimpleNamespace(title="E1", media=[_media(NEW), _media(OLD, "720")])
        chosen = select_media_version(item, "lowest", version_exists=_check(library))
        assert chosen.parts[0].file == OLD

    def test_version_with_a_missing_part_is_gone(self, library):
        library.create(OLD)
        library.create(NEW)
        old = _media(OLD, "720")
        old.parts.append(SimpleNamespace(file=OLD.replace(".mkv", ".cd2.mkv"), size=1))
        item = SimpleNamespace(title="E1", media=[old, _media(NEW)])
        chosen = select_media_version(item, "lowest", version_exists=_check(library))
        assert chosen.parts[0].file == NEW

    def test_every_caller_passes_the_check(self):
        """Pages that match pinned paths must agree with the run on which file is pinned."""
        import re
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        for name in ("core/app.py", "core/pinned_cli.py", "web/services/pinned_service.py"):
            source = (root / name).read_text(encoding="utf-8")
            calls = [source[m.end():m.end() + 700] for m in re.finditer(r"= resolve_pins_to_paths\(", source)]
            assert calls and all("version_exists=" in c for c in calls), name


class TestAuditUpgradeCheck:

    def _run(self, library):
        from web.services.cache_service import CacheService
        service = object.__new__(CacheService)
        mapping = library.mapping
        service._load_settings = MagicMock(return_value={
            "plex_url": "http://plex", "plex_token": "t",
            "path_mappings": [{"plex_path": mapping.plex_path, "real_path": mapping.real_path,
                               "cache_path": mapping.cache_path}]})
        service.get_ondeck_tracker = MagicMock(return_value={library.path(OLD): {"rating_key": "1"}})
        service._transfer_upgrade_tracking = MagicMock(return_value=True)
        plex = MagicMock()
        plex.fetchItem.return_value = SimpleNamespace(media=[_media(OLD, "720"), _media(NEW)])
        server = MagicMock(PlexServer=MagicMock(return_value=plex))
        with patch.dict(sys.modules, {"plexapi.server": server}):
            return service.check_for_upgrades([library.path(OLD, "cache")])

    def test_finds_the_new_file_when_plex_lists_the_old_one_first(self, library):
        library.create(NEW, "cache")
        assert self._run(library)["upgrades_resolved"] == 1

    def test_old_version_still_on_the_array_is_not_an_upgrade(self, library):
        library.create(OLD)
        library.create(NEW, "cache")
        assert self._run(library)["upgrades_found"] == 0


class TestRecentlyAdded:

    def test_row_describes_the_file_that_exists(self, library):
        from datetime import datetime
        from core.plex_api import PlexManager
        library.create(NEW)
        video = SimpleNamespace(type="movie", ratingKey=1, title="E1", addedAt=datetime.now(),
                                media=[_media(OLD, "720"), _media(NEW)])
        section = SimpleNamespace(key="1", type="movie", title="TV", recentlyAdded=lambda maxresults: [video])
        manager = object.__new__(PlexManager)
        manager.plex = MagicMock()
        manager.plex.library.sections.return_value = [section]

        items = manager.get_recently_added_media(
            [1], 7, version_preference="lowest", version_exists=_check(library)).items

        assert [f["file_path"] for f in items[0].version_files] == [NEW]
