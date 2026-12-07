"""A full array disk refuses the .plexcached rename; say that, not "Error copying".

Caching copies the file to the pool first, then renames the array original to
<name>.plexcached. On XFS the longer name can need a new directory block, so on
a disk with no free space left the rename fails with ENOSPC after the copy has
already succeeded (seen on an 18 TB disk with 28.7 KB free). The container only
mounts /mnt/user0, which reports free space for the whole array, so this cannot
be checked before copying. The log should name the cause and the fix, and the
original must be left exactly as it was.
"""

import errno
import logging
import os
import sys
from unittest.mock import MagicMock, patch

sys.modules.setdefault('fcntl', MagicMock())
for _mod in ['plexapi', 'plexapi.server', 'plexapi.video', 'plexapi.myplex',
             'plexapi.library', 'requests', 'apscheduler',
             'apscheduler.schedulers', 'apscheduler.schedulers.background',
             'apscheduler.triggers', 'apscheduler.triggers.cron',
             'apscheduler.triggers.interval']:
    sys.modules.setdefault(_mod, MagicMock())

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.file_operations import FileMover, PLEXCACHED_EXTENSION, get_partial_cache_path  # noqa: E402


def _mover(tmp_path):
    exclude_file = os.path.join(str(tmp_path), "exclude.txt")
    open(exclude_file, "w").close()
    file_utils = MagicMock()
    file_utils.is_docker = False
    file_utils.is_linux = True
    file_utils.copy_file_with_permissions = \
        lambda s, d, **kw: open(d, "wb").write(open(s, "rb").read())
    return FileMover(
        real_source="/mnt/user/media",
        cache_dir=os.path.join(str(tmp_path), "cache"),
        is_unraid=False,
        file_utils=file_utils,
        debug=False,
        mover_cache_exclude_file=exclude_file,
        create_plexcached_backups=True,
    )


def _setup(tmp_path):
    array_dir = tmp_path / "array" / "Season 01"
    array_dir.mkdir(parents=True)
    src = array_dir / "Show - S01E09.mkv"
    src.write_bytes(b"\xab" * 4096)
    cache_dir = tmp_path / "cache" / "Season 01"
    cache_dir.mkdir(parents=True)
    return str(src), str(cache_dir), str(cache_dir / "Show - S01E09.mkv")


def _move(tmp_path, refuse):
    """Run _move_to_cache with os.rename failing as `refuse` says for the backup rename"""
    src, cache_dir, final = _setup(tmp_path)
    mover = _mover(tmp_path)
    real_rename = os.rename

    def rename(a, b):
        if b == src + PLEXCACHED_EXTENSION:
            raise refuse(a, b)
        return real_rename(a, b)

    with patch("core.file_operations.os.rename", side_effect=rename), \
         patch("core.file_operations.get_console_lock"), \
         patch("tqdm.tqdm.write"), \
         patch("core.logging_config.mark_file_activity"):
        rc = mover._move_to_cache(src, cache_dir, final)
    return rc, src, final


def _disk_full(a, b):
    return OSError(errno.ENOSPC, "No space left on device", a, None, b)


def test_full_disk_is_named_as_the_cause(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        rc, src, final = _move(tmp_path, _disk_full)

    assert rc == 1
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "Show - S01E09.mkv" in errors[0]
    assert "array disk" in errors[0] and "is full" in errors[0]
    assert os.path.dirname(src) in errors[0]
    assert "Error copying to cache" not in errors[0]


def test_original_kept_and_cache_copy_removed(tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        rc, src, final = _move(tmp_path, _disk_full)

    assert os.path.getsize(src) == 4096
    assert not os.path.exists(src + PLEXCACHED_EXTENSION)
    assert not os.path.exists(final)
    assert not os.path.exists(get_partial_cache_path(final))
    # The copy was complete when it was removed
    assert "incomplete" not in caplog.text


def test_other_rename_errors_keep_the_general_message(tmp_path, caplog):
    def denied(a, b):
        return PermissionError(errno.EACCES, "Permission denied", a, None, b)

    with caplog.at_level(logging.ERROR):
        rc, src, final = _move(tmp_path, denied)

    assert rc == 1
    assert "Error copying to cache: PermissionError" in caplog.text
    assert "is full" not in caplog.text
