"""clean_exclude must keep pinned entries whose file is briefly missing.

It left them out of the stale set, then rewrote the file from
``exclude_files & cache_files``, which dropped them anyway.
"""

from unittest.mock import MagicMock


def test_pinned_entry_survives_cleanup(tmp_path):
    from web.services.maintenance_service import MaintenanceService

    svc = object.__new__(MaintenanceService)
    svc.exclude_file = tmp_path / "exclude.txt"
    svc.exclude_file.write_text("/c/a.mkv\n/c/gone.mkv\n/c/pinned.mkv\n", encoding="utf-8")
    svc._translate_host_to_container_path = lambda p: p
    svc._translate_container_to_host_path = lambda p: p
    svc.get_cache_files = MagicMock(return_value={"/c/a.mkv"})
    svc._get_pinned_cache_paths = MagicMock(return_value={"/c/pinned.mkv"})

    result = svc.clean_exclude(dry_run=False)

    assert result.success and result.affected_count == 1
    assert svc.exclude_file.read_text(encoding="utf-8") == "/c/a.mkv\n/c/pinned.mkv\n"
