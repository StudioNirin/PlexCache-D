"""Names near the filesystem's 255-byte limit (#250).

The temporary copy name `.<name>.pc-part` is 9 bytes longer than the real name,
and the backup `<name>.plexcached` 11 bytes longer, so a name that is fine on
its own could not be cached: Errno 36 at the copy, or at the backup rename
after the whole file had been copied.

The temporary name is now cut to fit when it has to. The backup name can't be
(restore, eviction and the audits find it by name), so a file whose backup name
won't fit is skipped before anything is copied. The final name never changes.

Windows can't hold 250-byte names in a temp folder, so the file tests lower the
limit by patching name_max and refuse longer names the way the filesystem does.
"""

import errno
import json
import logging
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.modules.setdefault('fcntl', MagicMock())
for _mod in ['plexapi', 'plexapi.server', 'plexapi.video', 'plexapi.myplex',
             'plexapi.library', 'requests', 'apscheduler',
             'apscheduler.schedulers', 'apscheduler.schedulers.background',
             'apscheduler.triggers', 'apscheduler.triggers.cron',
             'apscheduler.triggers.interval']:
    sys.modules.setdefault(_mod, MagicMock())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.file_operations import (  # noqa: E402
    FileMover, PARTIAL_EXTENSION, PLEXCACHED_EXTENSION, get_partial_cache_path, name_bytes,
)


def _named(length, prefix="Show - S01E09 - ", ext=".mkv"):
    """A file name of exactly `length` bytes"""
    return prefix + "x" * (length - len(prefix) - len(ext)) + ext


# --- The temporary name ---------------------------------------------------

class TestPartialName:
    def test_normal_name_is_unchanged(self):
        assert get_partial_cache_path("/mnt/cache/TV/Show - S01E01.mkv") == \
            os.path.join("/mnt/cache/TV", ".Show - S01E01.mkv" + PARTIAL_EXTENSION)

    def test_longest_name_that_fits_is_unchanged(self):
        name = _named(246)
        partial = os.path.basename(get_partial_cache_path("/mnt/cache/TV/" + name))
        assert partial == "." + name + PARTIAL_EXTENSION
        assert name_bytes(partial) == 255

    @pytest.mark.parametrize("length", [247, 250, 255])
    def test_longer_names_are_cut_to_fit(self, length):
        path = get_partial_cache_path("/mnt/cache/TV/" + _named(length))
        partial = os.path.basename(path)
        assert os.path.dirname(path) == "/mnt/cache/TV"
        assert name_bytes(partial) <= 255
        assert partial.startswith(".Show - S01E09 - xxx")
        assert partial.endswith(PARTIAL_EXTENSION)

    def test_cut_never_splits_a_character(self):
        # ’ is 3 bytes in UTF-8; put one on every byte position around the cut
        for shift in range(3):
            name = "Show - S01E09 - " + "a" * (220 + shift) + "’" * 10 + ".mkv"
            partial = os.path.basename(get_partial_cache_path("/mnt/cache/TV/" + name))
            assert name_bytes(partial) <= 255
            assert "�" not in partial
            os.fsencode(partial).decode("utf-8")  # valid UTF-8

    def test_same_file_same_name_different_files_different_names(self):
        a = "/mnt/cache/TV/" + _named(255)
        b = "/mnt/cache/TV/" + _named(255, ext=".srt")
        assert get_partial_cache_path(a) == get_partial_cache_path(a)
        assert get_partial_cache_path(a) != get_partial_cache_path(b)


# --- Caching ---------------------------------------------------------------

LIMIT = 60  # stands in for 255


def _too_long(path):
    return name_bytes(os.path.basename(path)) > LIMIT


def _mover(tmp_path, backups=True):
    exclude_file = os.path.join(str(tmp_path), "exclude.txt")
    open(exclude_file, "w").close()
    file_utils = MagicMock()
    file_utils.is_docker = False
    file_utils.is_linux = True

    def copy(src, dst, **kw):
        if _too_long(dst):
            raise OSError(errno.ENAMETOOLONG, "File name too long", dst)
        with open(src, "rb") as s, open(dst, "wb") as d:
            d.write(s.read())

    file_utils.copy_file_with_permissions = MagicMock(side_effect=copy)
    mover = FileMover(
        real_source="/mnt/user/media",
        cache_dir=os.path.join(str(tmp_path), "cache"),
        is_unraid=False,
        file_utils=file_utils,
        debug=False,
        mover_cache_exclude_file=exclude_file,
        create_plexcached_backups=backups,
    )
    return mover, file_utils


def _cache(tmp_path, name, backups=True):
    array_dir = tmp_path / "array" / "Season 01"
    array_dir.mkdir(parents=True)
    src = array_dir / name
    src.write_bytes(b"\xab" * 4096)
    cache_dir = tmp_path / "cache" / "Season 01"
    cache_dir.mkdir(parents=True)
    final = cache_dir / name
    mover, file_utils = _mover(tmp_path, backups)
    real_rename = os.rename

    def rename(a, b):
        if _too_long(b):
            raise OSError(errno.ENAMETOOLONG, "File name too long", a, None, b)
        return real_rename(a, b)

    with patch("core.file_operations.name_max", return_value=LIMIT), \
         patch("core.file_operations.os.rename", side_effect=rename), \
         patch("core.file_operations.get_console_lock"), \
         patch("tqdm.tqdm.write"), \
         patch("core.logging_config.mark_file_activity"):
        rc = mover._move_to_cache(str(src), str(cache_dir), str(final))
        partial = get_partial_cache_path(str(final))
    return rc, src, final, partial, file_utils


def test_backup_name_too_long_skips_before_copying(tmp_path, caplog):
    name = _named(LIMIT - 5)  # fits; with .plexcached it doesn't
    with caplog.at_level(logging.INFO):
        rc, src, final, partial, file_utils = _cache(tmp_path, name)

    assert rc == 5
    file_utils.copy_file_with_permissions.assert_not_called()
    assert src.read_bytes() == b"\xab" * 4096
    assert not os.path.exists(str(src) + PLEXCACHED_EXTENSION)
    assert not final.exists() and not os.path.exists(partial)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and name in warnings[0] and "stays on the array" in warnings[0]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_backup_name_that_fits_caches_as_before(tmp_path):
    name = _named(LIMIT - len(PLEXCACHED_EXTENSION))
    rc, src, final, partial, _ = _cache(tmp_path, name)

    assert rc == 0
    assert final.read_bytes() == b"\xab" * 4096
    assert os.path.exists(str(src) + PLEXCACHED_EXTENSION)
    assert not os.path.exists(partial)


def test_without_backups_a_long_name_caches_under_its_own_name(tmp_path):
    name = _named(LIMIT - 2)  # the old partial name would be 7 bytes over
    rc, src, final, partial, file_utils = _cache(tmp_path, name, backups=False)

    assert rc == 0
    assert final.name == name
    assert final.read_bytes() == b"\xab" * 4096
    assert not os.path.exists(partial)
    used = file_utils.copy_file_with_permissions.call_args[0][1]
    assert name_bytes(os.path.basename(used)) <= LIMIT


def test_skips_are_counted_in_the_summary(tmp_path, caplog):
    mover, _ = _mover(tmp_path)
    mover._move_file = MagicMock(return_value=5)
    cmd = (("/array/a.mkv", "/cache"), "/cache/a.mkv", 10, None)
    with caplog.at_level(logging.WARNING):
        mover._execute_move_commands([cmd], 1, 1, "cache", 10)
    assert "1 skipped (name too long for a .plexcached backup)" in caplog.text


# --- Leftovers and Move to Array --------------------------------------------

def test_stale_sweep_removes_a_cut_partial(tmp_path):
    mover, _ = _mover(tmp_path)
    final = tmp_path / "cache" / _named(LIMIT)
    final.parent.mkdir(parents=True)
    with patch("core.file_operations.name_max", return_value=LIMIT):
        partial = get_partial_cache_path(str(final))
    assert os.path.basename(partial) != "." + final.name + PARTIAL_EXTENSION
    with open(partial, "wb") as f:
        f.write(b"left by a crash")
    os.utime(partial, (0, 0))

    assert mover.cleanup_stale_partials([str(final.parent)]) == 1
    assert not os.path.exists(partial)


def test_move_to_array_with_a_long_name(tmp_path):
    settings_file = tmp_path / "plexcache_settings.json"
    settings_file.write_text(json.dumps({"path_mappings": []}), encoding="utf-8")
    (tmp_path / "data").mkdir()
    with patch("web.services.maintenance_service.SETTINGS_FILE", settings_file), \
         patch("web.services.maintenance_service.CONFIG_DIR", tmp_path), \
         patch("web.services.maintenance_service.DATA_DIR", tmp_path / "data"):
        from web.services.maintenance_service import MaintenanceService
        svc = MaintenanceService()
    svc.settings_file = settings_file
    svc.exclude_file = tmp_path / "plexcache_cached_files.txt"
    svc.timestamps_file = tmp_path / "data" / "timestamps.json"
    cache_root = tmp_path / "cache" / "TV"
    array_root = tmp_path / "user0" / "TV"
    cache_root.mkdir(parents=True)
    array_root.mkdir(parents=True)
    svc._get_paths = lambda: ([str(cache_root)], [str(array_root)])

    name = _named(LIMIT - 2)
    cache_file = cache_root / name
    cache_file.write_bytes(b"new" * 100)
    real_copy = svc._copy_with_progress

    def copy(src, dst, *a, **kw):
        if _too_long(dst):
            raise OSError(errno.ENAMETOOLONG, "File name too long", dst)
        return real_copy(src, dst, *a, **kw)

    with patch("core.file_operations.name_max", return_value=LIMIT), \
         patch.object(svc, "_copy_with_progress", side_effect=copy):
        result = svc.sync_to_array([str(cache_file)], dry_run=False)

    assert result.affected_count == 1, result.errors
    assert (array_root / name).read_bytes() == b"new" * 100
    assert not cache_file.exists()
    assert os.listdir(array_root) == [name]
