"""Backup Cleanup delete on .plexcached symlinks (#246).

A .plexcached that is a symlink to a cache file that no longer exists was
listed by the audit, but the delete checked os.path.exists(), which follows the
link, so every one was skipped as "File not found" and the action reported 0.
The delete now removes the link itself (never its target), and the completion
pill shows why files weren't deleted instead of only an error count.
"""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from jinja2 import Environment, FileSystemLoader


def _make_service(tmp_path):
    settings_file = tmp_path / "plexcache_settings.json"
    settings_file.write_text(json.dumps({"path_mappings": []}), encoding="utf-8")
    (tmp_path / "data").mkdir()
    with patch("web.services.maintenance_service.SETTINGS_FILE", settings_file), \
         patch("web.services.maintenance_service.CONFIG_DIR", tmp_path), \
         patch("web.services.maintenance_service.DATA_DIR", tmp_path / "data"):
        from web.services.maintenance_service import MaintenanceService
        return MaintenanceService()


def _symlink(target: Path, link: Path) -> None:
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError) as e:  # Windows without symlink rights
        pytest.skip(f"cannot create symlinks here: {e}")


@pytest.fixture
def svc(tmp_path):
    return _make_service(tmp_path)


@pytest.mark.parametrize("workers", [1, 2])
class TestDeleteSymlinkBackups:
    def test_dangling_link_is_removed(self, svc, tmp_path, workers):
        link = tmp_path / "array" / "Show.en.srt.plexcached"
        link.parent.mkdir()
        _symlink(tmp_path / "cache" / "gone" / "Show.en.srt", link)
        assert not link.exists() and link.is_symlink()

        result = svc.delete_plexcached([str(link)], dry_run=False, max_workers=workers)

        assert not os.path.lexists(link)
        assert result.affected_count == 1
        assert result.errors == []

    def test_link_target_is_left_alone(self, svc, tmp_path, workers):
        target = tmp_path / "cache" / "Movie.mkv"
        target.parent.mkdir()
        target.write_bytes(b"x" * 100)
        link = tmp_path / "array" / "Movie.mkv.plexcached"
        link.parent.mkdir()
        _symlink(target, link)

        svc.delete_plexcached([str(link)], dry_run=False, max_workers=workers)

        assert not os.path.lexists(link)
        assert target.read_bytes() == b"x" * 100

    def test_regular_backup_still_deleted(self, svc, tmp_path, workers):
        backup = tmp_path / "Movie.mkv.plexcached"
        backup.write_bytes(b"x")

        result = svc.delete_plexcached([str(backup)], dry_run=False, max_workers=workers)

        assert not backup.exists()
        assert result.affected_count == 1

    def test_message_names_what_was_not_deleted(self, svc, tmp_path, workers):
        backup = tmp_path / "A.mkv.plexcached"
        backup.write_bytes(b"x")
        missing = tmp_path / "B.mkv.plexcached"

        result = svc.delete_plexcached([str(backup), str(missing)], dry_run=False,
                                       max_workers=workers)

        assert result.message == "Deleted 1 backup file(s), 1 not deleted"
        assert any("File not found" in e for e in result.errors)


def test_message_unchanged_when_all_deleted(svc, tmp_path):
    backup = tmp_path / "A.mkv.plexcached"
    backup.write_bytes(b"x")
    assert svc.delete_plexcached([str(backup)], dry_run=False).message == "Deleted 1 backup file(s)"
    assert svc.delete_plexcached([str(backup)], dry_run=True).message == "Would delete 1 backup file(s)"


# ---------------------------------------------------------------------------
# Completion pill shows the reasons
# ---------------------------------------------------------------------------

TEMPLATES = Path(__file__).resolve().parent.parent / "web" / "templates"
_env = Environment(loader=FileSystemLoader(str(TEMPLATES)))
for _name in ("truncate_filename", "format_bytes", "format_time", "format_datetime"):
    _env.filters[_name] = lambda value, *args, **kwargs: value


def _render_completed(errors, affected_files=()):
    maint = {
        "state": "completed", "is_running": False, "queue_count": 0, "queue": [],
        "queue_paused": False, "queue_countdown": False,
        "result_message": "Deleted 0 backup file(s), 8 not deleted",
        "affected_count": len(affected_files), "affected_files": list(affected_files),
        "errors": errors, "completed_at": "2026-12-15T12:00:00", "elapsed_display": "1s",
    }
    html = _env.get_template("components/global_operation_banner.html").render(
        status={"state": "idle"}, maint_status=maint)
    assert 'data-state="maint-completed"' in html
    return html


def test_pill_lists_error_reasons():
    errors = [f"Show {i}.en.srt.plexcached: File not found" for i in range(8)]
    html = _render_completed(errors)
    for i in range(5):
        assert f"'Show {i}.en.srt.plexcached: File not found'," in html
    assert "Show 5.en.srt.plexcached" not in html  # first 5 only, then "+ N more errors"
    assert "more errors" in html


def test_pill_escapes_error_text():
    html = _render_completed(["<b>it's</b>: File not found"])
    assert "<b>it's</b>" not in html
    assert "&lt;b&gt;it&#39;s&lt;/b&gt;: File not found" in html


def test_pill_without_errors_has_no_error_rows():
    html = _render_completed([], affected_files=["/mnt/user0/A.mkv.plexcached"])
    assert "var errorLines = [\n" in html.replace("\r\n", "\n")
    assert "File not found" not in html
