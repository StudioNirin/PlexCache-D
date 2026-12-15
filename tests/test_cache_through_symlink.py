"""Caching a file whose array path is a symlink (#246).

"Use symlinks" leaves a link at the media's original location pointing at the
cache copy. If the cache path later changes, the next run caches the file
again: the copy reads through the link, and the link itself used to be renamed
to .plexcached. That backup pointed at the old cache folder, so it backed up
nothing and dangled once that folder was removed. The link is now removed
instead, and its target is left alone.
"""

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

from core.file_operations import FileMover, PLEXCACHED_EXTENSION  # noqa: E402


def _mover(tmp_path, create_backups=True):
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
        create_plexcached_backups=create_backups,
    )


def _symlink(target, link):
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError) as e:  # Windows without symlink rights
        pytest.skip(f"cannot create symlinks here: {e}")


def _run(mover, array_file, cache_dir, final):
    with patch("core.file_operations.get_console_lock"), \
         patch("tqdm.tqdm.write"), \
         patch("core.logging_config.mark_file_activity"):
        return mover._move_to_cache(str(array_file), str(cache_dir), str(final))


@pytest.fixture
def layout(tmp_path):
    """An array folder whose .srt is a link to a copy in an old cache folder."""
    old_cache = tmp_path / "old_cache" / "Movie (2012)"
    old_cache.mkdir(parents=True)
    old_copy = old_cache / "Movie (2012).en.srt"
    old_copy.write_bytes(b"subtitle text")

    array_dir = tmp_path / "array" / "Movie (2012)"
    array_dir.mkdir(parents=True)
    link = array_dir / "Movie (2012).en.srt"
    _symlink(old_copy, link)

    new_cache = tmp_path / "cache" / "Movie (2012)"
    new_cache.mkdir(parents=True)
    return old_copy, link, new_cache, new_cache / "Movie (2012).en.srt"


@pytest.mark.parametrize("create_backups", [True, False])
def test_link_is_removed_not_kept_as_backup(tmp_path, layout, create_backups):
    old_copy, link, new_cache, final = layout

    rc = _run(_mover(tmp_path, create_backups), link, new_cache, final)

    assert rc == 0
    assert final.read_bytes() == b"subtitle text"
    assert not os.path.lexists(link)
    assert not os.path.lexists(str(link) + PLEXCACHED_EXTENSION)
    assert old_copy.read_bytes() == b"subtitle text"  # the target is left alone


def test_regular_file_still_becomes_plexcached(tmp_path):
    array_dir = tmp_path / "array"
    array_dir.mkdir()
    src = array_dir / "Movie.mkv"
    src.write_bytes(b"\xab" * 1024)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    final = cache_dir / "Movie.mkv"

    rc = _run(_mover(tmp_path), src, cache_dir, final)

    assert rc == 0
    assert not src.exists()
    backup = str(src) + PLEXCACHED_EXTENSION
    assert os.path.isfile(backup) and not os.path.islink(backup)
