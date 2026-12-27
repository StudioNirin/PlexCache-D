"""Selecting rows in the Untracked Files table, in a real browser (#252).

Closed, a video's checkbox covers its whole group. Open, each file has its own
checkbox, so the video can be selected without its sidecars.

Skipped unless Playwright and Chrome or Chromium are installed.
"""

import os
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
from jinja2 import Environment, FileSystemLoader, select_autoescape  # noqa: E402

from web.services.maintenance_service import MaintenanceService, UntrackedFile  # noqa: E402

TEMPLATES = Path(__file__).resolve().parents[1] / "web" / "templates"
FOLDER = "/mnt/cache/Movies/Dune/"
VIDEO, NFO, SRT = FOLDER + "Dune.mkv", FOLDER + "Dune.nfo", FOLDER + "Dune.en.srt"


def _f(path):
    return UntrackedFile(
        cache_path=path, filename=os.path.basename(path), size=100, size_display="100 B",
        has_plexcached_backup=False, backup_path=None, has_array_duplicate=False,
        array_path=None, recommended_action="sync_to_array", age_days=1.0)


def _function(template, name):
    """Source of one top-level function in a template's script."""
    source = (TEMPLATES / "maintenance" / template).read_text(encoding="utf-8")
    start = source.index(f"function {name}(")
    return source[start:source.index("\n}\n", start) + 3]


def _html():
    groups = MaintenanceService.__new__(MaintenanceService)._group_untracked_by_video(
        [_f(VIDEO), _f(NFO), _f(SRT)])
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    rows = env.from_string(
        '{% from "maintenance/partials/untracked_rows.html" import untracked_rows %}'
        '{{ untracked_rows(groups) }}').render(groups=groups)
    partial = "partials/audit_results.html"
    script = "".join([
        "let selectedUntrackedFiles = new Set(); function updateUntrackedActions() {}\n",
        _function("index.html", "toggleUntrackedFile"),
        _function("index.html", "toggleSelectAllUntracked"),
        _function(partial, "toggleUntrackedGroup"),
        _function(partial, "syncGroupCheckbox"),
        _function(partial, "toggleGroupCheckbox"),
    ])
    return (f'<input type="checkbox" id="all" onclick="toggleSelectAllUntracked(this)">'
            f"<table><tbody>{rows}</tbody></table><script>{script}</script>")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        for options in ({"channel": "chrome"}, {}):
            try:
                b = p.chromium.launch(**options)
                break
            except sync_api.Error:
                continue
        else:
            pytest.skip("no Chrome or Chromium to run")
        yield b
        b.close()


@pytest.fixture
def page(browser):
    pg = browser.new_page()
    pg.set_content(_html())
    yield pg
    pg.close()


def _selected(page):
    return set(page.evaluate("[...selectedUntrackedFiles]"))


def _box(page, path):
    return page.locator(f'input[value="{path}"]')


def _toggle_row(page):
    page.locator(".untracked-group-row td").nth(1).click()


def test_closed_group_selects_every_file(page):
    _box(page, VIDEO).click()
    assert _selected(page) == {VIDEO, NFO, SRT}
    _box(page, VIDEO).click()
    assert _selected(page) == set()


def test_open_group_selects_only_the_video(page):
    _toggle_row(page)
    _box(page, VIDEO).click()
    assert _selected(page) == {VIDEO}
    assert not _box(page, NFO).is_checked()


def test_closing_a_partly_selected_group_shows_a_dash(page):
    _toggle_row(page)
    _box(page, VIDEO).click()
    _toggle_row(page)
    assert _box(page, VIDEO).evaluate("cb => cb.indeterminate")
    assert _selected(page) == {VIDEO}
    _toggle_row(page)
    assert not _box(page, VIDEO).evaluate("cb => cb.indeterminate")


def test_select_all_clears_the_dash(page):
    _toggle_row(page)
    _box(page, NFO).click()
    _toggle_row(page)
    page.locator("#all").click()
    assert not _box(page, VIDEO).evaluate("cb => cb.indeterminate")
    assert _selected(page) == {VIDEO, NFO, SRT}


def test_tooltip_says_what_the_checkbox_covers(page):
    assert "all 3 files" in _box(page, VIDEO).get_attribute("title")
    _toggle_row(page)
    assert _box(page, VIDEO).get_attribute("title") == "Selects this file only"
