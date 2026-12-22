"""The pin file is shared by the long-lived web app, the CLI and every run.

Each holds its own PinnedMediaTracker, so a tracker must see pins another
one wrote, and must never save its stale copy over them.
"""

import json
import multiprocessing
import os
import sys
import threading
import time

import pytest

import core.pinned_media as pinned_media
from core.pinned_media import PinnedMediaTracker


@pytest.fixture
def pin_file(tmp_path):
    return str(tmp_path / "pinned_media.json")


def _on_disk(pin_file):
    with open(pin_file, encoding="utf-8") as f:
        return set(json.load(f))


class TestSeesOtherWriters:
    def test_cli_pin_shows_in_long_lived_tracker(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        PinnedMediaTracker(pin_file).add_pin("2", "season", "Show - S2", added_by="cli")

        assert web.is_pinned("2")
        assert [p["rating_key"] for p in web.list_pins()] == ["2"]
        assert web.pinned_rating_keys() == {"2"}
        assert web.get_pin("2")["added_by"] == "cli"

    def test_cli_unpin_shows_in_long_lived_tracker(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        PinnedMediaTracker(pin_file).remove_pin("1")

        assert not web.is_pinned("1")
        assert web.list_pins() == []


class TestNoStaleOverwrite:
    def test_web_pin_keeps_cli_pin(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        PinnedMediaTracker(pin_file).add_pin("2", "season", "Show - S2", added_by="cli")

        web.add_pin("3", "movie", "C")

        assert _on_disk(pin_file) == {"1", "2", "3"}

    def test_web_unpin_keeps_cli_pin(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        PinnedMediaTracker(pin_file).add_pin("2", "season", "Show - S2", added_by="cli")

        assert web.remove_pin("1") is True

        assert _on_disk(pin_file) == {"2"}

    def test_pin_removed_by_a_run_stays_removed(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "Gone from Plex")
        PinnedMediaTracker(pin_file).remove_pin("1")  # a run pruning an orphan

        web.add_pin("3", "movie", "C")

        assert _on_disk(pin_file) == {"3"}

    def test_add_already_pinned_elsewhere_is_not_new(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        PinnedMediaTracker(pin_file).add_pin("2", "movie", "B", added_by="cli")

        assert web.add_pin("2", "movie", "B") is False
        assert web.get_pin("2")["added_by"] == "cli"


class TestFileChanges:
    def test_same_size_change_within_one_timestamp_tick_is_seen(self, pin_file):
        # Coarse timestamps and inode reuse can leave a changed file with
        # the same mtime, size and inode; a recently changed file is reread.
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        before = os.stat(pin_file)

        other = PinnedMediaTracker(pin_file)
        other.remove_pin("1")
        other.add_pin("2", "movie", "A")  # same length entry
        os.utime(pin_file, ns=(before.st_atime_ns, before.st_mtime_ns))

        assert web.pinned_rating_keys() == {"2"}

    def test_unreadable_file_keeps_loaded_pins(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        with open(pin_file, "w", encoding="utf-8") as f:
            f.write("{not json")

        assert web.is_pinned("1")

    def test_non_object_file_keeps_loaded_pins(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        with open(pin_file, "w", encoding="utf-8") as f:
            json.dump(["1"], f)

        assert web.is_pinned("1")

    def test_deleted_file_means_no_pins(self, pin_file):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        os.remove(pin_file)

        assert web.list_pins() == []

    def test_settled_file_is_not_reread(self, pin_file, monkeypatch):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        past = time.time() - 60
        os.utime(pin_file, (past, past))
        web.is_pinned("1")  # picks up the new mtime once
        opened = []
        real_open = open
        monkeypatch.setattr("builtins.open", lambda *a, **k: opened.append(a[0]) or real_open(*a, **k))

        web.is_pinned("1")
        web.list_pins()

        assert pin_file not in opened

    def test_recently_changed_file_is_reread(self, pin_file, monkeypatch):
        web = PinnedMediaTracker(pin_file)
        web.add_pin("1", "movie", "A")
        opened = []
        real_open = open
        monkeypatch.setattr("builtins.open", lambda *a, **k: opened.append(a[0]) or real_open(*a, **k))

        web.is_pinned("1")

        assert pin_file in opened


class _FakeFcntl:
    LOCK_EX = 2
    LOCK_UN = 8

    def __init__(self):
        self.calls = []

    def flock(self, handle, op):
        self.calls.append((handle.name, op))


class TestFileLock:
    def test_changes_hold_the_lock_while_saving(self, pin_file, monkeypatch):
        fake = _FakeFcntl()
        monkeypatch.setattr(pinned_media, "fcntl", fake)
        tracker = PinnedMediaTracker(pin_file)
        saved_while = []
        real_save = PinnedMediaTracker._save
        monkeypatch.setattr(
            PinnedMediaTracker, "_save",
            lambda self: saved_while.append(list(fake.calls)) or real_save(self),
        )

        tracker.add_pin("1", "movie", "A")
        tracker.remove_pin("1")

        lock_path = pin_file + ".lock"
        assert saved_while == [
            [(lock_path, fake.LOCK_EX)],
            [(lock_path, fake.LOCK_EX), (lock_path, fake.LOCK_UN), (lock_path, fake.LOCK_EX)],
        ]
        assert fake.calls[-1] == (lock_path, fake.LOCK_UN)

    def test_reads_take_no_lock(self, pin_file, monkeypatch):
        fake = _FakeFcntl()
        monkeypatch.setattr(pinned_media, "fcntl", fake)
        tracker = PinnedMediaTracker(pin_file)

        tracker.is_pinned("1")
        tracker.list_pins()

        assert fake.calls == []

    def test_lock_failure_still_saves(self, pin_file, monkeypatch):
        class Failing(_FakeFcntl):
            def flock(self, handle, op):
                raise OSError("no locks here")

        monkeypatch.setattr(pinned_media, "fcntl", Failing())
        tracker = PinnedMediaTracker(pin_file)

        assert tracker.add_pin("1", "movie", "A") is True
        assert _on_disk(pin_file) == {"1"}


def _pin_many(pin_file, prefix, count):
    tracker = PinnedMediaTracker(pin_file)
    for i in range(count):
        tracker.add_pin(f"{prefix}{i}", "movie", f"{prefix}{i}")


@pytest.fixture
def real_flock(monkeypatch):
    """The real fcntl module; conftest replaces it with a mock everywhere."""
    if not hasattr(os, "fork"):
        pytest.skip("needs real flock and fork (Linux)")
    mocked = sys.modules.pop("fcntl", None)
    try:
        import fcntl as real
    except ImportError:
        real = None
    finally:
        if mocked is not None:
            sys.modules["fcntl"] = mocked
    if real is None:
        pytest.skip("needs real flock (Linux)")
    monkeypatch.setattr(pinned_media, "fcntl", real)


@pytest.mark.usefixtures("real_flock")
class TestConcurrentWriters:
    def test_two_trackers_in_threads_lose_nothing(self, pin_file):
        threads = [
            threading.Thread(target=_pin_many, args=(pin_file, p, 40)) for p in ("a", "b")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(_on_disk(pin_file)) == 80

    def test_two_processes_lose_nothing(self, pin_file):
        ctx = multiprocessing.get_context("fork")
        procs = [ctx.Process(target=_pin_many, args=(pin_file, p, 40)) for p in ("a", "b")]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
            assert p.exitcode == 0

        assert len(_on_disk(pin_file)) == 80
