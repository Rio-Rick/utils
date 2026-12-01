"""resubmit(): history entries go back into the queue, grouped by tool, options and preset."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.core.dependency_manager import DependencySpec
from app.core.errors import ToolError
from app.core.history_manager import HistoryManager
from app.core.job_manager import JobManager
from app.core.jobs import ItemRecord, Job, JobState
from app.core.retry import resubmit
from app.core.services import Services
from app.tests.history_support import HistoryTool, OtherTool, add, entry_of, make_job, make_record, touch
from app.tools.base import BatchTool, WorkItem


class NeedsMissingProgram(HistoryTool):
    id = "test.needy"
    name = "Needy tool"
    config_domain = "needytest"
    requires = ("lmt_no_such_program",)


class RemovedTool(HistoryTool):
    id = "test.removed"
    name = "Removed tool"


@dataclass
class Submission:
    tool: BatchTool
    items: list[WorkItem]
    options: dict[str, Any]
    title: str
    preset: str


class FakeManager:
    """Stands in for the JobManager: builds a job from every submit() instead of running it."""

    def __init__(self) -> None:
        self.submitted: list[Submission] = []
        self.refuse: dict[str, ToolError] = {}  # tool id -> what submit() raises for it

    def submit(self, tool: BatchTool, items: Sequence[WorkItem], options: Mapping[str, Any], *, title: str = "", preset: str = "") -> Job:
        if tool.id in self.refuse:
            raise self.refuse[tool.id]
        self.submitted.append(Submission(tool, list(items), dict(options), title, preset))
        records = [ItemRecord(number, item) for number, item in enumerate(items, start=1)]
        return Job(len(self.submitted), tool, dict(options), records, title=title, preset=preset)


@pytest.fixture
def graph(services: Services) -> Services:
    for tool in (HistoryTool(), OtherTool(), NeedsMissingProgram()):
        services.plugins.register(tool)
    services.deps.register(
        DependencySpec(id="lmt_no_such_program", name="Imaginary program", description="Does not exist", kind="binary", binaries=("lmt-no-such-program",))
    )
    services.deps.status("lmt_no_such_program")  # cached, as the dependency check of the GUI would have done
    return services


@pytest.fixture
def history(tmp_path: Path, services: Services) -> Iterator[HistoryManager]:
    manager = HistoryManager(tmp_path / "db" / "history.sqlite3", services.config)
    yield manager
    manager.close()


class TestQueueing:
    def test_entries_with_the_same_tool_options_and_preset_form_one_job(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        first, second, third = (touch(tmp_path / name) for name in ("a.png", "b.png", "c.png"))
        entries = [
            entry_of(history, add(history, first, options={"quality": 40}, preset="Small")),
            entry_of(history, add(history, second, options={"quality": 40}, preset="Small")),
            entry_of(history, add(history, third, options={"quality": 90}, tool=OtherTool())),
        ]
        manager = FakeManager()
        result = resubmit(entries, graph, manager)
        small, other = manager.submitted
        assert (small.tool.id, small.title, small.preset) == ("test.history", "Retry: History tool", "Small")
        assert [item.source for item in small.items] == [first, second] and small.options["quality"] == 40
        assert (other.tool.id, other.preset) == ("test.other", "") and [item.source for item in other.items] == [third]
        assert other.options["quality"] == 90
        assert len(result.jobs) == 2 and result.queued == 3 and result.skipped == 0

    def test_different_options_make_separate_jobs(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        entries = [entry_of(history, add(history, source, options={"quality": q})) for q in (40, 90)]
        manager = FakeManager()
        resubmit(entries, graph, manager)
        assert [job.options["quality"] for job in manager.submitted] == [40, 90]

    def test_the_same_input_is_queued_only_once(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        entries = [entry_of(history, add(history, source, options={"quality": 40})) for _ in range(3)]
        manager = FakeManager()
        result = resubmit(entries, graph, manager)
        assert result.queued == 1 and len(manager.submitted[0].items) == 1

    def test_the_work_items_are_the_original_ones(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "in" / "a.png")
        entry = entry_of(history, add(history, source, index=3))
        manager = FakeManager()
        resubmit([entry], graph, manager)
        assert manager.submitted[0].items == [WorkItem(source, source.parent, extra={"index": 3})]

    def test_stored_options_win_but_unstored_ones_come_from_the_current_settings(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        graph.config.set("historytest", "quality", 60, save=False)
        graph.config.set("historytest", "secret", "from-config", save=False)
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), options={"quality": 40, "secret": "typed-in"}))
        manager = FakeManager()
        resubmit([entry], graph, manager)
        assert manager.submitted[0].options == {"quality": 40, "secret": "from-config"}  # the typed-in secret was never kept

    def test_entries_without_stored_options_use_the_current_settings(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        graph.config.set("app", "history.store_options", False, save=False)
        graph.config.set("historytest", "quality", 60, save=False)
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), options={"quality": 40}))
        assert entry.options is None
        manager = FakeManager()
        resubmit([entry], graph, manager)
        assert manager.submitted[0].options["quality"] == 60

    def test_nothing_to_retry_submits_nothing(self, graph: Services) -> None:
        manager = FakeManager()
        result = resubmit([], graph, manager)
        assert manager.submitted == [] and result.jobs == [] and result.queued == 0 and result.skipped == 0


class TestEntriesThatCannotRun:
    def test_entries_whose_files_are_gone_are_reported_not_queued(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        keep, lose = touch(tmp_path / "keep.png"), touch(tmp_path / "lose.png")
        kept, lost = entry_of(history, add(history, keep)), entry_of(history, add(history, lose))
        lose.unlink()
        manager = FakeManager()
        result = resubmit([kept, lost], graph, manager)
        assert [entry.id for entry in result.missing] == [lost.id] and result.queued == 1 and result.skipped == 1
        assert [item.source for item in manager.submitted[0].items] == [keep]

    def test_nothing_is_submitted_when_every_file_is_gone(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        entry = entry_of(history, add(history, source))
        source.unlink()
        manager = FakeManager()
        result = resubmit([entry], graph, manager)
        assert manager.submitted == [] and result.jobs == [] and result.missing == [entry]

    def test_a_merge_entry_needs_all_of_its_inputs(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        first, second = touch(tmp_path / "a.mp4"), touch(tmp_path / "b.mp4")
        record = make_record(None, work=WorkItem(None, tmp_path, "Merged video", {"sources": [first, second]}))
        entry = entry_of(history, add(history, first))
        merged = entry_of(history, history.record(make_job([record]), record))  # type: ignore[arg-type]
        second.unlink()
        result = resubmit([entry, merged], graph, FakeManager())
        assert result.missing == [merged] and result.queued == 1

    def test_a_tool_that_is_gone_is_reported(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), tool=RemovedTool()))
        result = resubmit([entry], graph, FakeManager())
        assert result.jobs == [] and result.unavailable == [(entry, "This tool is no longer available")]

    def test_a_tool_that_is_turned_off_is_reported(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        graph.config.set("plugins", "disabled", ["test.other"], save=False)
        source = touch(tmp_path / "a.png")
        off, on = entry_of(history, add(history, source, tool=OtherTool())), entry_of(history, add(history, source))
        result = resubmit([off, on], graph, FakeManager())
        assert result.queued == 1 and [(entry.id, "turned off" in reason) for entry, reason in result.unavailable] == [(off.id, True)]

    def test_a_missing_dependency_is_reported_with_its_name(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        entry = entry_of(history, add(history, touch(tmp_path / "a.png"), tool=NeedsMissingProgram()))
        result = resubmit([entry], graph, FakeManager())
        assert result.jobs == [] and result.unavailable == [(entry, "Missing: lmt_no_such_program")]

    def test_options_that_no_longer_validate_are_reported_instead_of_silently_changed(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        unlucky = entry_of(history, add(history, source, options={"quality": 13}))
        too_high = entry_of(history, add(history, source, options={"quality": 500}))
        result = resubmit([unlucky, too_high], graph, FakeManager())
        reasons = {entry.id: reason for entry, reason in result.unavailable}
        assert reasons[unlucky.id] == "Unlucky quality"
        assert reasons[too_high.id].startswith("Invalid settings (Quality")
        assert result.jobs == []

    def test_a_refusal_by_the_job_manager_only_affects_its_own_group(self, graph: Services, history: HistoryManager, tmp_path: Path) -> None:
        source = touch(tmp_path / "a.png")
        refused = entry_of(history, add(history, source))
        accepted = entry_of(history, add(history, source, tool=OtherTool()))
        manager = FakeManager()
        manager.refuse["test.history"] = ToolError("Too many files", detail="The batch limit is 2000\nmore")
        result = resubmit([refused, accepted], graph, manager)
        assert [job.tool.id for job in result.jobs] == ["test.other"]
        assert result.unavailable == [(refused, "Too many files (The batch limit is 2000)")]


class TestWithTheRealQueue:
    def test_a_conversion_can_be_run_again_from_the_history(self, services: Services, history: HistoryManager, qapp: object, tmp_path: Path, wait_until: Any) -> None:
        manager = JobManager(services, history=history)
        try:
            converter = services.plugins.get("image.converter")
            assert isinstance(converter, BatchTool)
            source = tmp_path / "pics" / "photo.png"
            source.parent.mkdir()
            Image.frombytes("RGB", (64, 48), os.urandom(64 * 48 * 3)).save(source)
            options = converter.resolve_options(services, overrides={"format": "webp", "quality": 55})
            items = converter.make_items(converter.expand_inputs([source.parent], options), options)
            first = manager.submit(converter, items, options, preset="WebP test")
            assert wait_until(lambda: first.finished, 30), first.summary()
            services.config.set("image", "converter.quality", 90, save=False)  # the stored 55 must still win

            result = resubmit(history.search(), services, manager)
            assert result.queued == 1 and result.skipped == 0
            (second,) = result.jobs
            assert wait_until(lambda: second.finished, 30), second.summary()
        finally:
            manager.shutdown()
        assert second.state is JobState.DONE and second.preset == "WebP test"
        assert second.options["format"] == "webp" and second.options["quality"] == 55
        first_output, second_output = first.items[0].result.primary_output, second.items[0].result.primary_output  # type: ignore[union-attr]
        assert second_output is not None and second_output.exists() and second_output != first_output
        assert history.count() == 2
