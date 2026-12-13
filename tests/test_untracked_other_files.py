"""Untracked Files lists videos first; files in folders with no untracked video
wait behind a summary row (#252).

A library with an .nfo beside every episode PlexCache already manages put tens
of thousands of sidecar rows in the table, which buried the new media the list
is there to find and made the page heavy. Those groups now stay out of the
page until the user asks for them, then join the table after the videos.
"""

import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest

pytest.importorskip("web.services.maintenance_service")

from jinja2 import Environment, FileSystemLoader, select_autoescape

from web.services.maintenance_service import AuditResults, MaintenanceService, UntrackedFile

TEMPLATE_ROOT = Path(__file__).resolve().parents[1] / "web" / "templates"


def _f(cache_path, size=100):
    return UntrackedFile(
        cache_path=cache_path,
        filename=os.path.basename(cache_path),
        size=size,
        size_display=f"{size} B",
        has_plexcached_backup=False,
        backup_path=None,
        has_array_duplicate=False,
        array_path=None,
        recommended_action="sync_to_array",
        age_days=1.0,
    )


def _service():
    return MaintenanceService.__new__(MaintenanceService)


def _results(files):
    svc = _service()
    results = AuditResults(cache_file_count=len(files), exclude_entry_count=0, timestamp_entry_count=0)
    results.untracked_files = files
    results.grouped_untracked, results.other_untracked_groups = svc._split_untracked_groups(
        svc._group_untracked_by_directory(files))
    (results.other_untracked_count,
     results.other_untracked_size_display,
     results.other_untracked_types) = svc._summarize_untracked_groups(results.other_untracked_groups)
    return results


# A new film, plus .nfo files and artwork beside episodes PlexCache manages.
LIBRARY = [
    _f("/mnt/cache/Movies/Dune (2021)/Dune (2021).mkv", 9000),
    _f("/mnt/cache/Movies/Dune (2021)/Dune (2021).nfo", 10),
    _f("/mnt/cache/TV/Show/Season 01/Show - S01E01.nfo", 10),
    _f("/mnt/cache/TV/Show/Season 01/Show - S01E02.nfo", 10),
    _f("/mnt/cache/TV/Show/Season 01/Show - S01E03.nfo", 10),
    _f("/mnt/cache/TV/Show/tvshow.nfo", 10),
    _f("/mnt/cache/TV/Show/poster.jpg", 500),
    _f("/mnt/cache/TV/Other/Season 02/Other - S02E01.nfo", 10),
]


class TestSplit:
    def test_folders_with_a_video_stay_in_the_list(self):
        results = _results(LIBRARY)
        assert [g["primary"].filename for g in results.grouped_untracked] == ["Dune (2021).mkv"]
        assert [c.filename for c in results.grouped_untracked[0]["children"]] == ["Dune (2021).nfo"]

    def test_folders_without_one_are_set_aside(self):
        results = _results(LIBRARY)
        other_files = {f.filename for g in results.other_untracked_groups
                       for f in [g["primary"], *g["children"]]}
        assert other_files == {
            "Show - S01E01.nfo", "Show - S01E02.nfo", "Show - S01E03.nfo",
            "tvshow.nfo", "poster.jpg", "Other - S02E01.nfo",
        }

    def test_nothing_is_lost(self):
        results = _results(LIBRARY)
        listed = [f for groups in (results.grouped_untracked, results.other_untracked_groups)
                  for g in groups for f in [g["primary"], *g["children"]]]
        assert sorted(f.cache_path for f in listed) == sorted(f.cache_path for f in LIBRARY)

    def test_only_videos_means_nothing_set_aside(self):
        results = _results([_f("/mnt/cache/Movies/A/A.mkv"), _f("/mnt/cache/Movies/B/B.mp4")])
        assert len(results.grouped_untracked) == 2
        assert results.other_untracked_groups == []
        assert results.other_untracked_count == 0


class TestSummary:
    def test_count_size_and_types(self):
        results = _results(LIBRARY)
        assert results.other_untracked_count == 6
        assert results.other_untracked_size_display == "550 B"
        assert results.other_untracked_types == [".nfo 5", ".jpg 1"]

    def test_counts_use_thousands_separators(self):
        files = [_f(f"/mnt/cache/TV/S/Season 01/E{i:04d}.nfo") for i in range(1200)]
        assert _service()._summarize_untracked_groups(
            _service()._split_untracked_groups(_service()._group_untracked_by_directory(files))[1]
        )[2] == [".nfo 1,200"]

    def test_long_tail_of_types_is_folded(self):
        names = ["a.nfo", "b.nfo", "c.jpg", "d.png", "e.txt", "f.xml", "noext"]
        groups = [{"primary": _f(f"/mnt/cache/X/{n}"), "children": []} for n in names]
        count, _, types = _service()._summarize_untracked_groups(groups)
        assert count == 7
        assert types[0] == ".nfo 2"
        assert len(types) == 5
        assert types[-1] == "2 more types"

    def test_file_without_extension_is_named(self):
        groups = [{"primary": _f("/mnt/cache/X/README"), "children": []}]
        assert _service()._summarize_untracked_groups(groups)[2] == ["no extension 1"]


def _env():
    return Environment(
        loader=FileSystemLoader(str(TEMPLATE_ROOT)),
        autoescape=select_autoescape(["html"]),
    )


def _render_audit(results):
    return _env().get_template("maintenance/partials/audit_results.html").render(
        results=results,
        cache_age="just now",
        dup_summary={"duplicate_count": 0, "orphan_count": 0, "orphan_bytes_display": None},
        static_url=lambda path: path,
    )


class TestAuditPage:
    def test_page_lists_videos_and_a_summary_not_the_sidecars(self):
        html = _render_audit(_results(LIBRARY))
        assert "Dune (2021).mkv" in html
        assert "Show - S01E01.nfo" not in html
        assert "tvshow.nfo" not in html
        assert 'id="untracked-other-footer"' in html
        assert "Show 6 other files" in html
        assert ".nfo 5" in html and ".jpg 1" in html
        assert 'onclick="loadOtherUntracked(this)"' in html

    def test_header_still_counts_every_untracked_file(self):
        html = _render_audit(_results(LIBRARY))
        # 8 files: the Dune group, the Season 01 and Show folder groups, one lone .nfo
        assert re.search(r"Untracked Files \(8 in 4 groups\)", html)

    def test_no_summary_row_when_every_folder_has_a_video(self):
        html = _render_audit(_results([_f("/mnt/cache/Movies/A/A.mkv")]))
        assert 'id="untracked-other-footer"' not in html
        assert 'onclick="loadOtherUntracked(this)"' not in html

    def test_sort_keeps_other_groups_after_the_videos(self):
        src = (TEMPLATE_ROOT / "maintenance" / "partials" / "audit_results.html").read_text(encoding="utf-8")
        assert "if (aOther !== bOther) return aOther ? 1 : -1;" in src


class TestOtherRowsRoute:
    def _client(self, results):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from web.routers import maintenance as maint_router

        app = FastAPI()
        app.include_router(maint_router.router, prefix="/maintenance")
        patcher = patch("web.routers.maintenance._get_cached_audit_results",
                        return_value=(results, None))
        return patcher, TestClient(app)

    def test_route_returns_the_set_aside_rows_marked_other(self):
        patcher, client = self._client(_results(LIBRARY))
        with patcher, client:
            r = client.get("/maintenance/audit/untracked-other")
        assert r.status_code == 200
        body = r.text
        assert "Show - S01E01.nfo" in body and "poster.jpg" in body
        assert "Dune (2021).mkv" not in body
        rows = re.findall(r"<tr\b[^>]*>", body)
        assert rows and all('data-other="1"' in row for row in rows)
        assert body.count('class="untracked-checkbox') == 6
        assert r.headers["Cache-Control"].startswith("no-cache")

    def test_route_rows_match_the_page_markup(self):
        """Loaded rows use the same macro as the page, so selection, grouping
        and the bulk actions treat them the same way."""
        results = _results(LIBRARY)
        page = _env().from_string(
            '{% from "maintenance/partials/untracked_rows.html" import untracked_rows %}'
            '{{ untracked_rows(groups) }}').render(groups=results.other_untracked_groups)
        patcher, client = self._client(results)
        with patcher, client:
            loaded = client.get("/maintenance/audit/untracked-other").text
        assert loaded.replace(' data-other="1"', "").split() == page.split()
