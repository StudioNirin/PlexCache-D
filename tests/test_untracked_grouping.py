"""Tests for the audit's untracked-files grouping.

This table pairs each video with its own sidecars for remediation; files that
belong to no untracked video are grouped by folder. It uses the same
ordered-bucket rule from ``core.media_grouping`` as every other grouped list,
so these lock in ownership, ordering and primary/children semantics.
"""

import pytest

pytest.importorskip("web.services.maintenance_service")

from web.services.maintenance_service import MaintenanceService, UntrackedFile


def _f(cache_path, size=100):
    import os
    return UntrackedFile(
        cache_path=cache_path,
        filename=os.path.basename(cache_path),
        size=size,
        size_display=f"{size} B",
        has_plexcached_backup=False,
        backup_path=None,
        has_array_duplicate=False,
        array_path=None,
        recommended_action="add_to_exclude",
    )


def _group(files, known_videos=()):
    return MaintenanceService._group_untracked_by_video(
        MaintenanceService.__new__(MaintenanceService), files, known_videos
    )


def _names(groups):
    return [(g["primary"].filename, [c.filename for c in g["children"]]) for g in groups]


class TestGroupUntrackedByVideo:
    def test_video_with_sidecars_becomes_one_group(self):
        result = _group([
            _f("/mnt/cache/Movies/Dune/Dune.mkv", 900),
            _f("/mnt/cache/Movies/Dune/Dune.en.srt", 50),
            _f("/mnt/cache/Movies/Dune/Dune.nfo", 50),
        ])
        assert len(result) == 1
        assert result[0]["primary"].filename == "Dune.mkv"
        assert [c.filename for c in result[0]["children"]] == ["Dune.en.srt", "Dune.nfo"]
        assert result[0]["folder"] == "Dune"
        assert result[0]["total_size_display"] == "1000 B"

    def test_lone_video_is_not_grouped(self):
        result = _group([_f("/mnt/cache/Movies/Dune/Dune.mkv")])
        assert len(result) == 1
        assert result[0]["children"] == []
        assert result[0]["folder"] is None

    def test_sidecars_without_video_group_under_folder(self):
        result = _group([
            _f("/mnt/cache/Movies/Dune/Dune.en.srt", 30),
            _f("/mnt/cache/Movies/Dune/Dune.nfo", 20),
        ])
        assert len(result) == 1
        assert result[0]["primary"].filename == "Dune.en.srt"
        assert [c.filename for c in result[0]["children"]] == ["Dune.nfo"]
        assert result[0]["folder"] == "Dune"

    def test_separate_directories_stay_separate(self):
        result = _group([
            _f("/mnt/cache/Movies/Dune/Dune.mkv"),
            _f("/mnt/cache/Movies/Dune/Dune.srt"),
            _f("/mnt/cache/TV/Sugar/S01E01.mkv"),
            _f("/mnt/cache/TV/Sugar/S01E01.srt"),
        ])
        assert len(result) == 2
        assert [g["folder"] for g in result] == ["Dune", "Sugar"]

    def test_directory_order_follows_first_seen_file(self):
        # Interleaved input must not reorder the directories — a group anchors
        # where its first file appeared.
        result = _group([
            _f("/mnt/cache/B/b.mkv"),
            _f("/mnt/cache/A/a.mkv"),
            _f("/mnt/cache/B/b.srt"),
            _f("/mnt/cache/A/a.srt"),
        ])
        assert [g["folder"] for g in result] == ["B", "A"]

    def test_each_video_in_a_directory_is_its_own_group(self):
        result = _group([
            _f("/mnt/cache/TV/Sugar/S01E01.mkv"),
            _f("/mnt/cache/TV/Sugar/S01E02.mkv"),
        ])
        assert _names(result) == [("S01E01.mkv", []), ("S01E02.mkv", [])]

    def test_empty_input(self):
        assert _group([]) == []


SEASON = "/mnt/cache/TV/Blade Runner 2099/Season 01/Blade Runner 2099 - "


class TestSidecarOwnership:
    """#252: one new episode took the whole season's .nfo files."""

    FILES = [_f(SEASON + n) for n in (
        "S01E01 - Hades.mkv", "S01E01 - Hades.nfo",
        "S01E02 - Birther of Worlds.nfo", "S01E03 - Ho, Ho, Folks.nfo")]
    EXPECTED = [
        ("Blade Runner 2099 - S01E01 - Hades.mkv", ["Blade Runner 2099 - S01E01 - Hades.nfo"]),
        ("Blade Runner 2099 - S01E02 - Birther of Worlds.nfo", ["Blade Runner 2099 - S01E03 - Ho, Ho, Folks.nfo"]),
    ]

    def test_other_episodes_sidecars_stay_out_of_the_new_one(self):
        known = [SEASON + "S01E02 - Birther of Worlds.mkv", SEASON + "S01E03 - Ho, Ho, Folks.mkv"]
        assert _names(_group(self.FILES, known)) == self.EXPECTED

    def test_also_when_the_other_videos_are_gone(self):
        assert _names(_group(self.FILES)) == self.EXPECTED

    def test_only_video_takes_the_folders_artwork(self):
        d = "/mnt/cache/Movies/Dune (2021)/"
        files = [_f(d + "Dune (2021).mkv"), _f(d + "movie.nfo"), _f(d + "poster.jpg")]
        assert _names(_group(files)) == [("Dune (2021).mkv", ["movie.nfo", "poster.jpg"])]

    def test_old_version_of_the_movie_is_not_another_video(self):
        d = "/mnt/cache/Movies/Dune (2021)/"
        files = [_f(d + "Dune (2021) [Bluray-1080p].mkv"), _f(d + "poster.jpg")]
        known = [d + "Dune (2021) [WEBDL-720p].mkv"]
        assert _names(_group(files, known)) == [("Dune (2021) [Bluray-1080p].mkv", ["poster.jpg"])]

    def test_shared_artwork_goes_to_no_video(self):
        d = "/mnt/cache/TV/Sugar/"
        files = [_f(d + "Sugar - S01E02.mkv"), _f(d + "season.jpg")]
        assert _names(_group(files, [d + "Sugar - S01E01.mkv"])) == [
            ("Sugar - S01E02.mkv", []), ("season.jpg", [])]

    def test_bracketed_names_are_separate_videos(self):
        d = "/mnt/cache/Anime/"
        files = [_f(d + "[Group] Show 02.mkv"), _f(d + "poster.jpg")]
        assert _names(_group(files, [d + "[Group] Show 01.mkv"])) == [
            ("[Group] Show 02.mkv", []), ("poster.jpg", [])]

    def test_names_sharing_a_prefix(self):
        d = "/mnt/cache/Movies/"
        files = [_f(d + n) for n in ("Movie 1.mkv", "Movie 1.5.nfo", "Movie 1.nfo", "Movie 10.nfo")]
        known = [d + "Movie 1.5.mkv", d + "Movie 10.mkv"]
        assert _names(_group(files, known)) == [
            ("Movie 1.mkv", ["Movie 1.nfo"]), ("Movie 1.5.nfo", ["Movie 10.nfo"])]


class TestKnownVideos:
    def test_cache_array_and_backups(self):
        svc = MaintenanceService.__new__(MaintenanceService)
        svc._cache_to_array_path = lambda p: p.replace("/mnt/cache/", "/mnt/user0/")
        known = svc._known_videos(
            [_f("/mnt/cache/TV/S/new.mkv"), _f("/mnt/cache/TV/S/new.nfo")],
            {"/mnt/cache/TV/S/new.mkv", "/mnt/cache/TV/S/new.nfo"},
            {"/mnt/user0/TV/S/a.mkv", "/mnt/user0/TV/S/a.nfo", "/mnt/user0/TV/Other/x.mkv"},
            {"/mnt/user0/TV/S/b.mkv.plexcached"},
        )
        assert sorted(p.replace("\\", "/") for p in known) == [
            "/mnt/cache/TV/S/a.mkv", "/mnt/cache/TV/S/b.mkv", "/mnt/cache/TV/S/new.mkv"]
