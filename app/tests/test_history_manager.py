"""HistoryManager: recording, searching, limits, and staying harmless when the database misbehaves."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app import paths
from app.core import history_manager as hm
from app.core.history_manager import HistoryEntry, HistoryManager
from app.core.job_manager import JobManager
from app.core.jobs import ErrorInfo, ItemState
from app.core.services import Services
from app.tests.history_support import (
    OtherTool,
    add,
    entry_of,
    make_job,
    make_record,
    touch,
)
from app.tools.base import BatchTool, WorkItem

DAY = 86400.0


@pytest.fixture
def history(tmp_path: Path, services: Services) -> Iterator[HistoryManager]:
    manager = HistoryManager(tmp_path / "db" / "history.sqlite3", services.config)
    yield manager
    manager.close()


def names(entries: Sequence[HistoryEntry]) -> list[str]:
    return [entry.name for entry in entries]


class TestRecording:
    def test_a_finished_item_is_stored_with_everything_the_history_page_shows(self, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "in" / "photo.png", 1000)
        output = touch(tmp_path / "out" / "photo.webp", 250)
        record = make_record(
            source,
            outputs=[output],
            message="Saved",
            duration=2.5,
            finished_at=1_700_000_000.0,
            meta={"input_size": 1000, "output_size": 250, "input_format": "PNG", "output_format": "WEBP"},
        )
        job = make_job([record], job_id=7, preset="WebP Small", options={"quality": 40, "secret": "hunter2"})
        entry = entry_of(history, history.record(job, record))  # type: ignore[arg-type]
        assert (entry.tool_id, entry.tool_name, entry.name) == ("test.history", "History tool", "photo.png")
        assert entry.inputs == (str(source),) and entry.outputs == (str(output),)
        assert (entry.input_format, entry.output_format) == ("PNG", "WEBP")
        assert (entry.input_size, entry.output_size) == (1000, 250)
        assert entry.duration == 2.5 and entry.finished_at == 1_700_000_000.0 and entry.started_at == 1_699_999_997.5
        assert entry.status == "done" and entry.ok and entry.message == "Saved" and entry.error == ""
        assert entry.preset == "WebP Small" and entry.options == {"quality": 40}  # the secret is not kept
        assert entry.primary_output == output and entry.output_dir == output.parent
        assert entry.batch.endswith("-7")

    def test_formats_and_sizes_default_to_the_files_themselves(self, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "clip.MKV", 300)
        output = touch(tmp_path / "clip.mp4", 120)
        entry = entry_of(history, add(history, source, outputs=[output]))
        assert (entry.input_format, entry.output_format) == ("MKV", "MP4")
        assert (entry.input_size, entry.output_size) == (300, 120)

    def test_sizes_of_files_that_do_not_exist_are_unknown(self, history: HistoryManager) -> None:
        entry = entry_of(history, add(history, "/nowhere/clip.mkv", outputs=[Path("/nowhere/clip.mp4")]))
        assert entry.input_size is None and entry.output_size is None

    def test_a_failure_keeps_the_error_but_not_the_technical_detail(self, history: HistoryManager, tmp_path: Path) -> None:
        error = ErrorInfo("Cannot decode the image", "Is the file damaged?", "Traceback (most recent call last):\n  File x")
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), ItemState.FAILED, error=error, message="Cannot decode the image"))
        assert entry.status == "failed" and not entry.ok
        assert entry.error == "Cannot decode the image" and entry.message == ""
        assert "Traceback" not in repr(entry)
        assert entry.outputs == () and entry.primary_output is None and entry.output_dir is None

    def test_skipped_and_cancelled_items_are_recorded_too(self, history: HistoryManager, tmp_path: Path) -> None:
        skipped = entry_of(history, add(history, touch(tmp_path / "a.png"), ItemState.SKIPPED, message="Already exists"))
        cancelled = entry_of(history, add(history, touch(tmp_path / "b.png"), ItemState.CANCELLED, message="Cancelled"))
        assert (skipped.status, skipped.ok, skipped.message) == ("skipped", True, "Already exists")
        assert (cancelled.status, cancelled.ok) == ("cancelled", False)

    @pytest.mark.parametrize("state", [ItemState.QUEUED, ItemState.RUNNING])
    def test_unfinished_items_are_not_recorded(self, history: HistoryManager, tmp_path: Path, state: ItemState) -> None:
        record = make_record(touch(tmp_path / "a.png"), state)
        assert history.record(make_job([record]), record) is None and history.count() == 0

    def test_the_enabled_setting_is_honoured_at_every_call(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        record = make_record(touch(tmp_path / "a.png"))
        services.config.set("app", "history.enabled", False, save=False)
        assert not history.enabled and history.record(make_job([record]), record) is None and history.count() == 0
        services.config.set("app", "history.enabled", True, save=False)
        assert history.enabled and history.record(make_job([record]), record) is not None and history.count() == 1

    def test_options_are_kept_only_when_asked_for(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        assert entry_of(history, add(history, source, options={"quality": 40})).options == {"quality": 40}
        services.config.set("app", "history.store_options", False, save=False)
        assert entry_of(history, add(history, source, options={"quality": 40})).options is None

    def test_oversized_options_are_dropped_instead_of_stored(self, history: HistoryManager, tmp_path: Path) -> None:
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), options={"quality": 40, "notes": "x" * hm.MAX_OPTIONS_JSON}))
        assert entry.options is None and entry.status == "done"

    def test_values_that_json_cannot_represent_are_stored_as_text(self, history: HistoryManager, tmp_path: Path) -> None:
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), options={"folder": Path("/some/where"), "quality": 40}))
        assert entry.options == {"folder": "/some/where", "quality": 40}

    def test_overlong_texts_are_cut(self, history: HistoryManager, tmp_path: Path) -> None:
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), message="x" * 5000))
        assert len(entry.message) == hm.MAX_TEXT and entry.message.endswith("\u2026")

    def test_the_work_item_can_be_rebuilt_to_run_it_again(self, history: HistoryManager, tmp_path: Path) -> None:
        record = make_record(touch(tmp_path / "in" / "a.png"), index=4)
        entry = entry_of(history, history.record(make_job([record]), record))  # type: ignore[arg-type]
        assert entry.work_item() == record.work
        assert entry.work_item().extra == {"index": 4}

    def test_merge_items_keep_all_their_inputs(self, history: HistoryManager, tmp_path: Path) -> None:
        first, second = touch(tmp_path / "a.mp4", 10), touch(tmp_path / "b.mp4", 20)
        record = make_record(None, work=WorkItem(None, tmp_path, "Merged video", {"sources": (first, second), "index": 1}))
        entry = entry_of(history, history.record(make_job([record]), record))  # type: ignore[arg-type]
        assert entry.name == "Merged video" and entry.inputs == (str(first), str(second)) and entry.input_size == 30
        rebuilt = entry.work_item()
        assert rebuilt.source is None and rebuilt.label == "Merged video" and rebuilt.sources == (first, second)

    def test_subscribers_hear_about_new_entries_and_deletions(self, history: HistoryManager, tmp_path: Path) -> None:
        calls: list[int] = []
        unsubscribe = history.subscribe(lambda: calls.append(1))
        entry_id = add(history, touch(tmp_path / "a.png"))
        history.delete([entry_id])
        assert calls == [1, 1]
        unsubscribe()
        unsubscribe()  # harmless
        add(history, touch(tmp_path / "b.png"))
        assert calls == [1, 1]

    def test_a_failing_subscriber_does_not_break_recording(self, history: HistoryManager, tmp_path: Path) -> None:
        def broken() -> None:
            raise RuntimeError("bug in a page")

        history.subscribe(broken)
        add(history, touch(tmp_path / "a.png"))
        assert history.count() == 1


@pytest.fixture
def populated(history: HistoryManager) -> HistoryManager:
    """Five entries (oldest first); none of the paths exist, only their text matters here."""
    add(history, "/library/pictures/photo.png", outputs=[Path("/library/converted/photo.webp")], preset="Small WebP", finished_at=100.0)
    add(history, "/library/movies/holiday clip.mp4", tool=OtherTool(), outputs=[Path("/library/gifs/holiday.gif")], finished_at=200.0)
    add(history, "/library/pictures/broken.jpg", ItemState.FAILED, error=ErrorInfo("Cannot decode: truncated file"), finished_at=300.0)
    add(history, "/library/pictures/100%_sure.png", finished_at=400.0)
    add(history, "/library/docs/notes.txt", ItemState.SKIPPED, tool=OtherTool(), message="Already exists", finished_at=500.0)
    return history


class TestSearching:
    def test_newest_entries_come_first_and_paging_works(self, populated: HistoryManager) -> None:
        assert names(populated.search()) == ["notes.txt", "100%_sure.png", "broken.jpg", "holiday clip.mp4", "photo.png"]
        assert names(populated.search(limit=2)) == ["notes.txt", "100%_sure.png"]
        assert names(populated.search(limit=2, offset=2)) == ["broken.jpg", "holiday clip.mp4"]
        assert populated.search(limit=0) == [] and populated.count() == 5

    def test_every_word_has_to_match_somewhere(self, populated: HistoryManager) -> None:
        assert names(populated.search("photo webp")) == ["photo.png"]  # the name, and the output file or preset
        assert populated.search("photo holiday") == []
        assert names(populated.search("  pictures   ")) == ["100%_sure.png", "broken.jpg", "photo.png"]

    def test_matching_ignores_case_and_covers_paths_tools_presets_and_messages(self, populated: HistoryManager) -> None:
        assert names(populated.search("HOLIDAY")) == ["holiday clip.mp4"]
        assert names(populated.search("/gifs/")) == ["holiday clip.mp4"]  # an output path
        assert names(populated.search("truncated")) == ["broken.jpg"]  # the error
        assert names(populated.search("already")) == ["notes.txt"]  # the message
        assert names(populated.search("small")) == ["photo.png"]  # the preset
        assert names(populated.search("other")) == ["notes.txt", "holiday clip.mp4"]  # the tool name

    def test_wildcard_characters_are_matched_literally(self, populated: HistoryManager, tmp_path: Path) -> None:
        assert names(populated.search("%")) == ["100%_sure.png"]
        assert names(populated.search("_")) == ["100%_sure.png"]
        add(populated, "/library/odd/back\\slash.txt", finished_at=600.0)
        assert names(populated.search("\\")) == ["back\\slash.txt"]
        assert populated.search("'; DROP TABLE entries; --") == [] and populated.count() == 6

    def test_filtering_by_tool_and_status(self, populated: HistoryManager) -> None:
        assert names(populated.search(tool_id="test.other")) == ["notes.txt", "holiday clip.mp4"]
        assert names(populated.search(status="failed")) == ["broken.jpg"]
        assert names(populated.search("png", tool_id="test.history", status="done")) == ["100%_sure.png", "photo.png"]
        assert populated.count(tool_id="test.other") == 2 and populated.count("png") == 2 and populated.count(status="cancelled") == 0

    def test_the_tools_in_the_history_are_listed_once_each(self, populated: HistoryManager) -> None:
        assert populated.tools() == [("test.history", "History tool"), ("test.other", "Other tool")]

    def test_entries_of_one_job_share_a_batch(self, history: HistoryManager, tmp_path: Path) -> None:
        records = [make_record(touch(tmp_path / f"f{n}.png"), index=n, finished_at=100.0 + n) for n in (1, 2, 3)]
        job = make_job(records, job_id=5)
        ids = [history.record(job, record) for record in records]
        add(history, touch(tmp_path / "other.png"), job_id=6)
        batch = history.batch(entry_of(history, ids[0]).batch)  # type: ignore[arg-type]
        assert [entry.id for entry in batch] == ids
        assert history.get(10_000) is None and history.batch("nope") == []


class TestRemoving:
    def test_delete_removes_only_the_given_entries(self, history: HistoryManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hm, "_DELETE_CHUNK", 2)  # force several statements
        ids = [add(history, touch(tmp_path / f"{n}.png")) for n in range(6)]
        assert history.delete([ids[0], ids[1], ids[2], ids[4], 9999]) == 4
        assert sorted(entry.id for entry in history.search()) == [ids[3], ids[5]]
        assert history.delete([]) == 0

    def test_clear_removes_everything_and_reports_how_many(self, history: HistoryManager, tmp_path: Path) -> None:
        for n in range(3):
            add(history, touch(tmp_path / f"{n}.png"))
        calls: list[int] = []
        history.subscribe(lambda: calls.append(1))
        assert history.clear() == 3 and history.count() == 0 and history.search() == []
        assert history.clear() == 0
        assert calls == [1]  # nothing changed the second time

    def test_the_newest_entries_survive_the_entry_limit(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        ids = [add(history, touch(tmp_path / f"{n}.png"), finished_at=100.0 + n) for n in range(5)]
        services.config.set("app", "history.max_entries", 3, save=False)
        assert history.prune() == 2
        assert [entry.id for entry in history.search()] == [ids[4], ids[3], ids[2]]

    def test_old_entries_expire(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        now = time.time()
        add(history, touch(tmp_path / "old.png"), finished_at=now - 10 * DAY)
        fresh = add(history, touch(tmp_path / "fresh.png"), finished_at=now - DAY)
        services.config.set("app", "history.retention_days", 7, save=False)
        assert history.prune() == 1
        assert [entry.id for entry in history.search()] == [fresh]

    def test_zero_means_no_limit(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        services.config.set("app", "history.max_entries", 0, save=False)
        services.config.set("app", "history.retention_days", 0, save=False)
        for n in range(5):
            add(history, touch(tmp_path / f"{n}.png"), finished_at=1.0 + n)  # ancient
        assert history.prune() == 0 and history.count() == 5

    def test_the_limits_are_applied_while_recording(self, history: HistoryManager, services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hm, "PRUNE_EVERY", 4)
        services.config.set("app", "history.max_entries", 3, save=False)
        ids = [add(history, touch(tmp_path / f"{n}.png"), finished_at=100.0 + n) for n in range(8)]
        assert [entry.id for entry in history.search()] == [ids[7], ids[6], ids[5]]

    def test_the_limits_are_applied_when_the_history_is_opened(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        for n in range(5):
            add(history, touch(tmp_path / f"{n}.png"))
        history.close()
        services.config.set("app", "history.max_entries", 2, save=False)
        reopened = HistoryManager(history.path, services.config)
        try:
            assert reopened.count() == 2
        finally:
            reopened.close()


class TestRecentActivity:
    def test_recent_tools_are_listed_newest_first(self, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        add(history, source, finished_at=100.0)
        add(history, source, tool=OtherTool(), finished_at=200.0)
        add(history, source, ItemState.FAILED, finished_at=300.0)  # failures count as use as well
        assert history.recent_tools() == ["test.history", "test.other"]
        assert history.recent_tools(limit=1) == ["test.history"] and history.recent_tools(limit=0) == []

    def test_recent_files_are_existing_outputs_listed_once(self, history: HistoryManager, tmp_path: Path) -> None:
        old, gone, new = (touch(tmp_path / "out" / name) for name in ("old.png", "gone.png", "new.png"))
        add(history, tmp_path / "1.png", outputs=[old], finished_at=100.0)
        add(history, tmp_path / "2.png", outputs=[gone], finished_at=200.0)
        add(history, tmp_path / "3.png", outputs=[old, new], tool=OtherTool(), finished_at=300.0)
        add(history, tmp_path / "4.png", ItemState.FAILED, finished_at=400.0)
        gone.unlink()
        files = history.recent_files()
        assert [recent.path for recent in files] == [old, new]
        assert files[0].tool_id == "test.other" and files[0].finished_at == 300.0
        assert [recent.path for recent in history.recent_files(limit=1)] == [old]
        assert history.recent_files(limit=0) == []


class TestRobustness:
    def test_entries_survive_closing_and_reopening(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        add(history, touch(tmp_path / "a.png"))
        history.close()
        assert history.close() is None  # closing twice is harmless
        reopened = HistoryManager(history.path, services.config)
        try:
            assert reopened.available and names(reopened.search()) == ["a.png"]
        finally:
            reopened.close()

    def test_a_closed_history_does_nothing(self, history: HistoryManager, tmp_path: Path) -> None:
        record = make_record(touch(tmp_path / "a.png"))
        history.close()
        assert not history.available
        assert history.record(make_job([record]), record) is None
        assert history.search() == [] and history.count() == 0 and history.get(1) is None and history.tools() == []
        assert history.delete([1]) == 0 and history.clear() == 0 and history.prune() == 0
        assert history.recent_tools() == [] and history.recent_files() == []

    def test_a_location_that_cannot_be_created_disables_the_history(self, services: Services, tmp_path: Path) -> None:
        blocker = touch(tmp_path / "file")
        manager = HistoryManager(blocker / "history.sqlite3", services.config)  # a folder cannot be made below a file
        record = make_record(touch(tmp_path / "a.png"))
        assert not manager.available and manager.record(make_job([record]), record) is None and manager.search() == []
        manager.close()

    def test_a_damaged_database_is_set_aside_and_replaced(self, services: Services, tmp_path: Path) -> None:
        path = tmp_path / "db" / "history.sqlite3"
        path.parent.mkdir()
        path.write_bytes(b"this is certainly not a database " * 64)
        manager = HistoryManager(path, services.config)
        try:
            assert manager.available
            add(manager, touch(tmp_path / "a.png"))
            assert manager.count() == 1
            (kept,) = list(path.parent.glob("history.sqlite3.corrupt-*"))
            assert kept.read_bytes().startswith(b"this is certainly")
        finally:
            manager.close()

    def test_a_database_that_is_merely_busy_is_left_alone(self, services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        path = tmp_path / "db" / "history.sqlite3"
        HistoryManager(path, services.config).close()

        def locked(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(hm.sqlite3, "connect", locked)
        manager = HistoryManager(path, services.config)
        assert not manager.available
        assert path.exists() and not list(path.parent.glob("*.corrupt-*"))

    def test_database_errors_never_reach_the_caller(self, history: HistoryManager, tmp_path: Path) -> None:
        record = make_record(touch(tmp_path / "a.png"))
        add(history, touch(tmp_path / "b.png"))
        history._conn.close()  # type: ignore[union-attr]  # every statement fails from now on
        assert history.record(make_job([record]), record) is None
        assert history.search() == [] and history.count() == 0 and history.get(1) is None
        assert history.delete([1]) == 0 and history.clear() == 0 and history.prune() == 0

    def test_failed_prune_rolls_back_earlier_deletions(self, history: HistoryManager, services: Services, tmp_path: Path) -> None:
        now = time.time()
        add(history, touch(tmp_path / "old.png"), finished_at=now - 10 * DAY)
        add(history, touch(tmp_path / "fresh.png"), finished_at=now - 2)
        add(history, touch(tmp_path / "new.png"), finished_at=now - 1)
        services.config.set("app", "history.retention_days", 1, save=False)
        services.config.set("app", "history.max_entries", 1, save=False)
        assert history._conn is not None
        history._conn.execute(
            "CREATE TRIGGER fail_prune BEFORE DELETE ON entries "
            "WHEN OLD.name = 'fresh.png' BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )

        assert history.prune() == 0
        assert history.count() == 3

    def test_several_threads_can_use_the_history_at_once(self, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        errors: list[BaseException] = []

        def writer(number: int) -> None:
            try:
                for n in range(25):
                    record = make_record(source, index=n + 1, finished_at=1000.0 + number * 100 + n)
                    assert history.record(make_job([record], job_id=number), record) is not None
            except Exception as exc:
                errors.append(exc)

        def reader() -> None:
            try:
                for _ in range(25):
                    history.search("a.png", limit=10)
                    history.count()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)] + [threading.Thread(target=reader)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert not errors and history.count() == 100


class TestInTheApplication:
    def test_services_keep_the_history_in_the_data_directory(self, user_dir: Path) -> None:
        graph = Services.create(user_dir=user_dir, with_history=True, configure_logging=False, user_plugins=False, entry_points=False)
        try:
            assert graph.history is not None and graph.history.available
            assert graph.history.path == paths.data_dir() / "history.sqlite3" and graph.history.path.exists()
        finally:
            graph.close()
        assert graph.history is not None and not graph.history.available

    def test_a_real_conversion_lands_in_the_history(self, services: Services, history: HistoryManager, qapp: object, tmp_path: Path, wait_until: Any) -> None:
        manager = JobManager(services, history=history)
        try:
            converter = services.plugins.get("image.converter")
            assert isinstance(converter, BatchTool)
            source = tmp_path / "pics" / "photo.png"
            source.parent.mkdir()
            Image.frombytes("RGB", (64, 48), os.urandom(64 * 48 * 3)).save(source)
            options = converter.resolve_options(services, overrides={"format": "jpeg"})
            items = converter.make_items(converter.expand_inputs([source.parent], options), options)
            job = manager.submit(converter, items, options, preset="JPG 80%")
            assert wait_until(lambda: job.finished, 30), job.summary()
        finally:
            manager.shutdown()
        (entry,) = history.search()
        assert entry.tool_id == "image.converter" and entry.status == "done" and entry.preset == "JPG 80%"
        assert entry.inputs == (str(source),) and entry.input_format == "PNG" and entry.output_format in {"JPEG", "JPG"}
        assert entry.primary_output is not None and entry.primary_output.exists()
        assert entry.input_size == source.stat().st_size and entry.output_size == entry.primary_output.stat().st_size
        assert entry.options is not None and entry.options["format"] == "jpeg" and entry.duration >= 0
        assert history.recent_tools() == ["image.converter"] and [r.path for r in history.recent_files()] == [entry.primary_output]
