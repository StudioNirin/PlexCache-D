"""A file being played stays on cache, with its sidecars (#261).

files_to_skip holds real paths, but the move-back check compared it with the
cache path, so the two never matched. A file with a .plexcached backup was then
reported as a failed move, and one without was released to the Unraid mover
while it was being played.
"""

import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

for _mod in ("plexapi", "plexapi.server", "plexapi.video", "plexapi.myplex",
             "plexapi.exceptions", "requests"):
    if _mod not in sys.modules:
        sys.modules[_mod] = MagicMock()

from core.app import PlexCacheApp  # noqa: E402
from core.file_operations import (  # noqa: E402
    CacheTimestampTracker,
    FileFilter,
    OnDeckTracker,
    WatchlistTracker,
)

PLAYING = "Show - S01E01.mkv"
PLAYING_SUB = "Show - S01E01.en.srt"
WATCHED = "Show - S01E02.mkv"
WATCHED_SUB = "Show - S01E02.en.srt"


class Env:
    def __init__(self, tmp_path):
        self.cache_root = str(tmp_path / "cache")
        self.array_root = str(tmp_path / "array")
        self.exclude = tmp_path / "exclude.txt"
        for root in (self.cache_root, self.array_root):
            os.makedirs(os.path.join(root, "TV", "Show", "Season 01"))
        names = (PLAYING, PLAYING_SUB, WATCHED, WATCHED_SUB)
        for name in names:
            with open(self.cache(name), "wb") as f:
                f.write(b"0" * 100)
        self.exclude.write_text("".join(f"{self.cache(n)}\n" for n in names), encoding="utf-8")

        self.tracker = CacheTimestampTracker(str(tmp_path / "timestamps.json"))
        for video, sub in ((PLAYING, PLAYING_SUB), (WATCHED, WATCHED_SUB)):
            self.tracker.record_cache_time(self.cache(video), source="ondeck")
            self.tracker.associate_files({self.cache(video): [self.cache(sub)]})

        self.file_filter = FileFilter(
            real_source=self.array_root,
            cache_dir=self.cache_root,
            is_unraid=False,
            mover_cache_exclude_file=str(self.exclude),
            timestamp_tracker=self.tracker,
            cache_retention_hours=0,
            ondeck_tracker=OnDeckTracker(str(tmp_path / "ondeck.json")),
            watchlist_tracker=WatchlistTracker(str(tmp_path / "watchlist.json")),
        )

        app = object.__new__(PlexCacheApp)
        app.config_manager = MagicMock()
        app.config_manager.cache.watched_move = True
        app.config_manager.cache.cache_eviction_mode = "fifo"
        app.config_manager.cache.cache_eviction_threshold_percent = 90
        app.config_manager.paths.cache_dir = self.cache_root
        app.config_manager.paths.real_source = self.array_root
        app.config_manager.paths.path_mappings = []
        app.system_detector = MagicMock(is_unraid=True)
        app.file_path_modifier = MagicMock()
        app.file_path_modifier.convert_real_to_cache.side_effect = (
            lambda p: (p.replace(self.array_root, self.cache_root, 1), None))
        app.file_path_modifier.convert_cache_to_real.side_effect = (
            lambda p: (p.replace(self.cache_root, self.array_root, 1), None))
        app.file_filter = self.file_filter
        app.file_mover = MagicMock(_successful_array_moves=[], path_modifier=app.file_path_modifier)
        app.timestamp_tracker = self.tracker
        app.ondeck_tracker = MagicMock()
        app.watchlist_tracker = MagicMock()
        app.ondeck_items = set()
        app.watchlist_items = set()
        app.pinned_paths_cache = set()
        app.files_to_skip = [self.real(PLAYING)]
        app.media_to_array = []
        app.media_to_cache = []
        app.all_active_media = []
        app.sibling_map = {}
        app.source_map = {}
        app.media_info_map = {}
        app.dry_run = False
        app._stop_requested = False
        app._move_back_exclude_paths = []
        app.restored_count = app.restored_bytes = 0
        app.evicted_count = app.evicted_bytes = 0
        self.app = app

    def cache(self, name):
        return os.path.join(self.cache_root, "TV", "Show", "Season 01", name)

    def real(self, name):
        return os.path.join(self.array_root, "TV", "Show", "Season 01", name)

    def excluded(self):
        return set(self.exclude.read_text(encoding="utf-8").split("\n")) - {""}


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# -- move-back decision ----------------------------------------------------------

def test_playing_video_and_its_subtitle_are_not_moved_back(env):
    to_move, _, exclude_paths = env.file_filter.get_files_to_move_back_to_array(
        set(), set(), {env.real(PLAYING)})
    assert set(to_move) == {env.real(WATCHED), env.real(WATCHED_SUB)}
    assert set(exclude_paths) == {env.cache(WATCHED), env.cache(WATCHED_SUB)}


def test_everything_moves_back_when_nothing_is_playing(env):
    to_move, _, _ = env.file_filter.get_files_to_move_back_to_array(set(), set(), set())
    assert set(to_move) == {env.real(n) for n in (PLAYING, PLAYING_SUB, WATCHED, WATCHED_SUB)}


# -- whole move step -------------------------------------------------------------

def _run_moves(env, moved=()):
    """Queue the move-backs and run _move_files; `moved` are the files that arrive."""
    def move(files, destination):
        if destination == "array":
            env.app.file_mover._successful_array_moves = [env.cache(n) for n in moved]

    env.app._check_files_to_move_back_to_array()
    with patch.object(env.app, "_share_has_array_side", return_value=True), \
         patch.object(env.app, "_run_smart_eviction", return_value=(0, 0)), \
         patch.object(env.app, "_safe_move_files", side_effect=move):
        env.app._move_files()


def test_playing_file_without_backup_is_not_released(env):
    _run_moves(env)
    assert env.excluded() == {env.cache(PLAYING), env.cache(PLAYING_SUB)}
    assert not env.tracker.is_released(env.cache(PLAYING))
    assert env.tracker.is_released(env.cache(WATCHED))


def test_playing_file_with_backup_gives_no_warning_and_no_count(env, caplog):
    for name in (WATCHED, WATCHED_SUB):
        os.remove(env.cache(name))
    with open(env.real(PLAYING) + ".plexcached", "wb") as f:
        f.write(b"0" * 100)

    with caplog.at_level(logging.INFO):
        _run_moves(env)
        env.app._log_results_summary()

    assert "failed to move to array" not in caplog.text
    assert "[RESTORE] Returning to array" not in caplog.text
    assert "[RESULTS] Moved to array: 0 files" in caplog.text


# -- results line ----------------------------------------------------------------

def _back_up_watched(env):
    for name in (WATCHED, WATCHED_SUB):
        with open(env.real(name) + ".plexcached", "wb") as f:
            f.write(b"0" * 100)


def test_results_count_only_moves_that_finished(env, caplog):
    _back_up_watched(env)
    with caplog.at_level(logging.INFO):
        _run_moves(env, moved=[WATCHED])
        env.app._log_results_summary()
    assert "1 file(s) failed to move to array" in caplog.text
    assert "[RESULTS] Moved to array: 1 files" in caplog.text


def test_dry_run_results_count_what_was_planned(env, caplog):
    _back_up_watched(env)
    env.app.dry_run = True
    with caplog.at_level(logging.INFO):
        _run_moves(env)
        env.app._log_results_summary()
    assert "[RESULTS] Would move to array: 2 files" in caplog.text


# -- eviction and reclaim --------------------------------------------------------

def _evict(env, names):
    app = env.app
    app.dry_run = False
    with patch.object(app, "_get_effective_cache_limit", return_value=(1000, "")), \
         patch.object(app, "_get_plexcache_tracked_size",
                      return_value=(400, [env.cache(n) for n in names])), \
         patch.object(app, "_get_fifo_eviction_candidates",
                      return_value=[env.cache(n) for n in names]), \
         patch("core.app.get_disk_usage", return_value=MagicMock(used=950)), \
         patch("core.app.get_array_direct_path", side_effect=lambda p: p):
        return app._run_smart_eviction()


def test_eviction_leaves_the_playing_file_and_its_subtitle(env):
    for name in (PLAYING, WATCHED):
        with open(env.real(name) + ".plexcached", "wb") as f:
            f.write(b"0" * 100)

    evicted, _ = _evict(env, [PLAYING, PLAYING_SUB, WATCHED])

    assert evicted == 1
    assert os.path.exists(env.cache(PLAYING))
    assert os.path.exists(env.cache(PLAYING_SUB))
    assert os.path.exists(env.real(PLAYING) + ".plexcached")
    assert not os.path.exists(env.cache(WATCHED))


def test_eviction_does_nothing_when_only_playing_files_qualify(env, caplog):
    with caplog.at_level(logging.INFO):
        assert _evict(env, [PLAYING]) == (0, 0)
    assert "all are being played" in caplog.text
    assert os.path.exists(env.cache(PLAYING))


def test_reclaim_leaves_a_playing_file_released(env):
    for name in (PLAYING, WATCHED):
        env.tracker.mark_released(env.cache(name))
    env.app._cache_space_constrained = True
    env.app._safe_move_files = MagicMock()

    # Released sidecars come back with their video
    assert env.app._reclaim_released_if_constrained() == 2
    moved, destination = env.app._safe_move_files.call_args.args
    assert set(moved) == {env.real(WATCHED), env.real(WATCHED_SUB)}
    assert destination == "array"
    assert env.tracker.is_released(env.cache(PLAYING))
