"""Regression tests for issue #254: media copy paths must apply PUID/PGID ownership.

PlexCache-D runs as root inside Docker so it can move files of any ownership.
Every media-copy path that uses shutil.copy2() or chunked open()+copystat()
must apply PUID/PGID (or source file) ownership via apply_file_ownership();
otherwise 0660 files end up root:root and become unreadable by Plex (nobody:users)
once restored to the array.
"""

import json
import os
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

for _mod_name in [
    "plexapi",
    "plexapi.server",
    "plexapi.video",
    "plexapi.myplex",
    "plexapi.exceptions",
    "requests",
]:
    if _mod_name not in sys.modules:
        sys.modules[_mod_name] = MagicMock()

from conftest import create_test_file  # noqa: E402


class TestCliCopyOwnership:
    """CLI paths in core/app.py and core/file_operations.py."""

    def test_cli_upgrade_backup_chowns_new_plexcached(self, tmp_path, monkeypatch):
        """core/app.py _handle_upgrade_plexcached applies PUID/PGID to the new backup."""
        from core.app import PlexCacheApp

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        array_dir = tmp_path / "array" / "Movies"
        cache_dir = tmp_path / "cache" / "Movies"
        array_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)

        old_real = str(array_dir / "Movie.1080p.mkv")
        new_real = str(array_dir / "Movie.2160p.mkv")
        old_backup = old_real + ".plexcached"
        new_backup = new_real + ".plexcached"
        new_cache = str(cache_dir / "Movie.2160p.mkv")

        create_test_file(old_backup, size_bytes=1024)
        create_test_file(new_cache, size_bytes=2048)

        app = object.__new__(PlexCacheApp)
        app.files_to_skip = []
        app.config_manager = MagicMock()
        app.config_manager.cache.create_plexcached_backups = True
        app.config_manager.cache.backup_upgraded_files = True

        with patch("core.app.get_array_direct_path", side_effect=lambda p: p), \
             patch("core.app.find_matching_plexcached", return_value=old_backup), \
             patch("core.app.get_media_identity", return_value="movie"), \
             patch("core.system_utils.os.chown", create=True) as mock_chown:
            app._handle_upgrade_plexcached(old_real, new_real, "1234", new_cache)

        assert os.path.isfile(new_backup)
        mock_chown.assert_any_call(new_backup, 99, 100)

    @pytest.mark.parametrize("with_old_plexcached", [True, False])
    def test_cli_eviction_copies_chown_array_destination(self, tmp_path, monkeypatch, with_old_plexcached):
        """core/app.py _run_smart_eviction applies PUID/PGID on both upgrade and no-backup copies."""
        from core.app import PlexCacheApp
        from core.system_utils import DiskUsage

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        cache_root = tmp_path / "cache"
        array_root = tmp_path / "array"
        cache_movies = cache_root / "Movies"
        array_movies = array_root / "Movies"
        cache_movies.mkdir(parents=True)
        array_movies.mkdir(parents=True)

        cache_file = str(cache_movies / "Movie.2160p.mkv")
        array_file = str(array_movies / "Movie.2160p.mkv")
        create_test_file(cache_file, size_bytes=4096)

        old_plexcached = None
        if with_old_plexcached:
            old_plexcached = str(array_movies / "Movie.1080p.mkv.plexcached")
            create_test_file(old_plexcached, size_bytes=1024)

        mapping = MagicMock()
        mapping.enabled = True
        mapping.cache_path = str(cache_movies)
        mapping.real_path = str(array_movies)

        app = object.__new__(PlexCacheApp)
        app.files_to_skip = []
        app.dry_run = False
        app.all_active_media = []
        app.media_to_cache = []
        app.file_path_modifier = None
        app.evicted_files = []
        app.config_manager = MagicMock()
        app.config_manager.cache.cache_eviction_mode = "fifo"
        app.config_manager.cache.cache_eviction_threshold_percent = 50
        app.config_manager.cache.cache_drive_size_bytes = 0
        app.config_manager.cache.cleanup_empty_folders = False
        app.config_manager.cache.check_hardlinks_on_restore = False
        app.config_manager.paths.cache_dir = str(cache_root)
        app.config_manager.paths.path_mappings = [mapping]
        app.config_manager.paths.real_source = str(array_root)
        app.timestamp_tracker = MagicMock()
        app.watchlist_tracker = MagicMock()
        app.ondeck_tracker = MagicMock()
        app.file_mover = MagicMock()
        app.file_filter = MagicMock()
        app._get_effective_cache_limit = MagicMock(return_value=(8192, "8KB"))
        app._get_plexcache_tracked_size = MagicMock(return_value=(4096, [cache_file]))
        app._get_fifo_eviction_candidates = MagicMock(return_value=[cache_file])
        app._remove_from_exclude_file = MagicMock()

        with patch("core.app.get_disk_usage", return_value=DiskUsage(8192, 6000, 2192)), \
             patch("core.app.get_array_direct_path", side_effect=lambda p: p), \
             patch("core.app.get_media_identity", return_value="movie"), \
             patch("core.app.find_matching_plexcached", return_value=old_plexcached), \
             patch("core.system_utils.os.chown", create=True) as mock_chown:
            evicted_count, _ = app._run_smart_eviction()

        assert evicted_count == 1
        assert os.path.isfile(array_file)
        mock_chown.assert_any_call(array_file, 99, 100)

    def test_plexcached_migration_honors_puid_pgid(self, tmp_path, monkeypatch):
        """core/file_operations.py PlexcachedMigration applies PUID/PGID overrides."""
        from core.file_operations import PlexcachedMigration

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        cache_file = tmp_path / "cache" / "Movie.mkv"
        array_dir = tmp_path / "array"
        cache_file.parent.mkdir(parents=True)
        array_dir.mkdir(parents=True)
        create_test_file(str(cache_file), size_bytes=2048)

        array_file = str(array_dir / "Movie.mkv")
        plexcached_file = array_file + ".plexcached"

        mig = object.__new__(PlexcachedMigration)
        mig.is_unraid = True
        mig._migration_lock = threading.Lock()
        mig._active_files = {}
        mig._migrated = 0
        mig._completed_bytes = 0
        mig._errors = 0
        mig._print_progress = MagicMock()

        with patch("core.system_utils.os.chown", create=True) as mock_chown:
            rc = mig._migrate_single_file((str(cache_file), array_file, plexcached_file))

        assert rc == 0
        assert os.path.isfile(plexcached_file)
        mock_chown.assert_any_call(plexcached_file, 99, 100)


class TestWebServiceCopyOwnership:
    """Web service paths in web/services/cache_service.py and maintenance_service.py."""

    def test_cache_service_upgrade_backup_chowns_new_plexcached(self, tmp_path, monkeypatch):
        """web/services/cache_service.py _handle_upgrade_plexcached applies PUID/PGID."""
        import web.services.cache_service as cs_mod

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        settings_file = tmp_path / "plexcache_settings.json"
        settings = {"create_plexcached_backups": True, "backup_upgraded_files": True}
        settings_file.write_text(json.dumps(settings), encoding="utf-8")
        data_dir = tmp_path / "data"
        data_dir.mkdir()

        with patch.object(cs_mod, "SETTINGS_FILE", settings_file), \
             patch.object(cs_mod, "CONFIG_DIR", tmp_path), \
             patch.object(cs_mod, "DATA_DIR", data_dir):
            svc = cs_mod.CacheService()

        array_dir = tmp_path / "array" / "Movies"
        cache_dir = tmp_path / "cache" / "Movies"
        array_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)

        old_real = str(array_dir / "OldMovie.mkv")
        new_real = str(array_dir / "NewMovie.mkv")
        old_backup = old_real + ".plexcached"
        new_backup = new_real + ".plexcached"
        new_cache = str(cache_dir / "NewMovie.mkv")

        create_test_file(old_backup, size_bytes=1024)
        create_test_file(new_cache, size_bytes=2048)

        with patch.object(cs_mod, "get_array_direct_path", side_effect=lambda p: p), \
             patch.object(cs_mod, "get_media_identity", return_value="movie"), \
             patch.object(cs_mod, "find_matching_plexcached", return_value=old_backup), \
             patch("core.system_utils.os.chown", create=True) as mock_chown:
            svc._handle_upgrade_plexcached(
                old_real_path=old_real,
                new_real_path=new_real,
                new_cache_path=new_cache,
                rating_key="999",
                settings=settings,
            )

        assert os.path.isfile(new_backup)
        mock_chown.assert_any_call(new_backup, 99, 100)

    def test_cache_service_evict_file_chowns_array_copy(self, tmp_path, monkeypatch):
        """web/services/cache_service.py evict_file applies PUID/PGID when copying to array."""
        import web.services.cache_service as cs_mod

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        cache_movies = tmp_path / "cache" / "Movies"
        array_movies = tmp_path / "array" / "Movies"
        cache_movies.mkdir(parents=True)
        array_movies.mkdir(parents=True)

        cache_file = str(cache_movies / "Movie.mkv")
        array_file = str(array_movies / "Movie.mkv")
        create_test_file(cache_file, size_bytes=2048)

        settings = {
            "path_mappings": [
                {
                    "name": "Movies",
                    "cache_path": str(cache_movies),
                    "real_path": str(array_movies),
                    "cacheable": True,
                    "enabled": True,
                }
            ],
            "cleanup_empty_folders": False,
        }
        settings_file = tmp_path / "plexcache_settings.json"
        settings_file.write_text(json.dumps(settings), encoding="utf-8")
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        exclude_file = tmp_path / "plexcache_cached_files.txt"
        exclude_file.write_text(cache_file + "\n", encoding="utf-8")

        with patch.object(cs_mod, "SETTINGS_FILE", settings_file), \
             patch.object(cs_mod, "CONFIG_DIR", tmp_path), \
             patch.object(cs_mod, "DATA_DIR", data_dir):
            svc = cs_mod.CacheService()
        svc.settings_file = settings_file
        svc.exclude_file = exclude_file
        svc.timestamps_file = data_dir / "timestamps.json"

        with patch.object(cs_mod, "get_array_direct_path", side_effect=lambda p: p), \
             patch.object(svc, "_get_pinned_cache_paths", return_value=set()), \
             patch("core.system_utils.os.chown", create=True) as mock_chown:
            res = svc.evict_file(cache_file)

        assert res["success"] is True
        assert os.path.isfile(array_file)
        mock_chown.assert_any_call(array_file, 99, 100)

    def test_maintenance_copy_with_progress_chowns_destination(self, tmp_path, monkeypatch):
        """web/services/maintenance_service.py _copy_with_progress applies PUID/PGID."""
        from web.services.maintenance_service import MaintenanceService

        monkeypatch.setenv("PUID", "99")
        monkeypatch.setenv("PGID", "100")

        src = tmp_path / "src.mkv"
        dst = tmp_path / "dst.mkv"
        create_test_file(str(src), size_bytes=2048)

        svc = object.__new__(MaintenanceService)

        with patch("core.system_utils.os.chown", create=True) as mock_chown:
            svc._copy_with_progress(str(src), str(dst))

        assert dst.is_file()
        assert dst.stat().st_size == 2048
        mock_chown.assert_called_once_with(str(dst), 99, 100)
