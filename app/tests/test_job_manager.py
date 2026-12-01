"""JobManager: scheduling, limits, error policy, retries, cancel, pause, history hook and shutdown.

Most tests drive a fake tool whose items block on events the test controls, so the order of
events is deterministic. One test at the end runs the real image converter on a worker thread.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.core import job_manager as jm
from app.core.errors import Cancelled, DependencyMissing, ToolError
from app.core.job_manager import JobManager
from app.core.jobs import ItemState, Job, JobState
from app.engines.process import nice_for
from app.tools.base import BatchTool, Category, ItemResult, RunContext, WorkItem

ALL = "*"  # in Script.held: every item waits for the gate


class Script:
    """What the fake tool does; shared by the test (GUI thread) and the workers."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.gate = threading.Event()
        self.held: set[str] = set()
        self.released: set[str] = set()  # held items that may go on while the others keep waiting
        self.started: list[str] = []
        self.attempts: dict[str, int] = {}
        self.fail_times: dict[str, int] = {}
        self.raises: dict[str, BaseException] = {}
        self.nice: dict[str, int] = {}
        self.checkpoint_after_gate = True
        self.active = 0
        self.peak = 0

    def holds(self, name: str) -> bool:
        return ALL in self.held or name in self.held


class FakeTool(BatchTool):
    id = "test.fake"
    name = "Fake tool"
    description = "Test double"
    category = Category.OTHER
    config_domain = "app"

    def __init__(self, script: Script) -> None:
        self.script = script

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        script, name = self.script, item.name
        with script.lock:
            script.started.append(name)
            script.attempts[name] = attempt = script.attempts.get(name, 0) + 1
            script.active += 1
            script.peak = max(script.peak, script.active)
        script.nice[name] = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
        try:
            ctx.log("working")
            ctx.progress(0.5, "halfway")
            if script.holds(name):
                while not script.gate.wait(0.005) and name not in script.released:
                    if ctx.control.cancelled:
                        raise Cancelled
            if script.checkpoint_after_gate:
                ctx.progress(0.9, "almost done")  # a pause point
            if name in script.raises:
                raise script.raises[name]
            if attempt <= script.fail_times.get(name, 0):
                raise ToolError(f"{name} failed", hint="Try again", detail="line one\nline two")
            assert item.source is not None
            return ItemResult(outputs=[item.source.with_suffix(".out")], message=f"processed {name}", meta={"attempt": attempt})
        finally:
            with script.lock:
                script.active -= 1


class FakeHistory:
    """Stands in for the HistoryManager: remembers what it was asked to record."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str, ItemState]] = []
        self.fail = False

    def record(self, job: Job, record: Any) -> None:
        if self.fail:
            raise RuntimeError("the database is locked")
        self.calls.append((job.id, record.name, record.state))


class Recorder:
    """The manager's signals, in the order they arrived."""

    def __init__(self, manager: JobManager) -> None:
        self.events: list[tuple[str, int]] = []
        self.activity: list[int] = []
        self.idle = 0
        self.lines: list[tuple[int, str]] = []
        manager.job_added.connect(lambda job: self.events.append(("job_added", job)))
        manager.job_finished.connect(lambda job: self.events.append(("job_finished", job)))
        manager.job_removed.connect(lambda job: self.events.append(("job_removed", job)))
        manager.item_finished.connect(lambda job, index: self.events.append(("item_finished", index)))
        manager.activity_changed.connect(lambda count: self.activity.append(count))
        manager.queue_idle.connect(self._on_idle)
        manager.log_added.connect(lambda job, line: self.lines.append((job, line)))

    def _on_idle(self) -> None:
        self.idle += 1

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events]

    def ids(self, kind: str) -> list[int]:
        return [value for name, value in self.events if name == kind]


def make_items(tmp_path: Path, *names: str, sizes: Mapping[str, int] | None = None) -> list[WorkItem]:
    """Real input files (the size based queue modes look at their size)."""
    folder = tmp_path / "in"
    folder.mkdir(exist_ok=True)
    items = []
    for name in names:
        path = folder / name
        path.write_bytes(b"x" * (sizes or {}).get(name, 10))
        items.append(WorkItem(path, folder))
    return items


def configure(services: Any, values: Mapping[str, Any]) -> None:
    for dotted, value in values.items():
        domain, key = dotted.split(".", 1)
        services.config.set(domain, key, value, save=False)


@pytest.fixture
def script() -> Iterator[Script]:
    state = Script()
    yield state
    state.gate.set()  # never leave a worker blocked behind a failed test


@pytest.fixture
def tool(script: Script) -> FakeTool:
    return FakeTool(script)


@pytest.fixture
def manager(services: Any, qapp: object) -> Iterator[JobManager]:
    instance = JobManager(services)
    yield instance
    instance.shutdown()


@pytest.fixture
def history() -> FakeHistory:
    return FakeHistory()


@pytest.fixture
def recording_manager(services: Any, qapp: object, history: FakeHistory) -> Iterator[JobManager]:
    instance = JobManager(services, history=history)
    yield instance
    instance.shutdown()


def finish(wait_until: Callable[..., bool], *jobs: Job, timeout: float = 20.0) -> None:
    for job in jobs:
        assert wait_until(lambda job=job: job.finished, timeout), f"job {job.id} did not finish: {job.summary()}"


def states(job: Job) -> list[ItemState]:
    return [record.state for record in job.items]


class TestRunning:
    def test_runs_every_item_and_reports_the_results(self, manager, tool, tmp_path, wait_until) -> None:
        events = Recorder(manager)
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {}, title="Three files", preset="Quick")
        finish(wait_until, job)
        assert job.state is JobState.DONE and job.title == "Three files" and job.preset == "Quick"
        assert states(job) == [ItemState.DONE] * 3
        assert all(r.fraction == 1.0 and r.attempts == 1 and r.message == f"processed {r.name}" for r in job.items)
        assert [path.name for path in job.outputs] == ["a.out", "b.out", "c.out"]
        assert job.progress == 1.0 and job.finished_at is not None and job.duration >= 0
        kinds = events.kinds()
        assert kinds[0] == "job_added" and kinds[-1] == "job_finished" and kinds.count("item_finished") == 3
        assert wait_until(lambda: events.idle == 1)
        assert events.activity == [1, 0]
        assert manager.running_count == 0 and manager.active_jobs() == []

    def test_progress_and_log_lines_reach_the_job_while_it_runs(self, manager, tool, script, tmp_path, wait_until) -> None:
        script.held = {"a"}
        job = manager.submit(tool, make_items(tmp_path, "a"), {})
        record = job.items[0]
        assert wait_until(lambda: record.fraction == pytest.approx(0.5))
        assert record.message == "halfway" and job.progress == pytest.approx(0.5) and job.state is JobState.RUNNING
        assert wait_until(lambda: any("a: working" in line for line in job.log))
        script.gate.set()
        finish(wait_until, job)
        assert record.fraction == 1.0 and job.progress == 1.0

    def test_job_changes_are_announced_without_flooding(self, manager, tool, tmp_path, wait_until) -> None:
        changes: list[int] = []
        manager.job_changed.connect(changes.append)
        job = manager.submit(tool, make_items(tmp_path, *[f"f{n}" for n in range(30)]), {})
        finish(wait_until, job)
        assert changes and changes[-1] == job.id
        assert len(changes) < job.total // 2  # counters are coalesced; only a handful of announcements for 30 instant items

    def test_works_without_a_history(self, services, qapp, tool, tmp_path, wait_until) -> None:
        assert services.history is None
        manager = JobManager(services)
        try:
            job = manager.submit(tool, make_items(tmp_path, "a"), {})
            finish(wait_until, job)
            assert job.state is JobState.DONE
        finally:
            manager.shutdown()

    def test_runs_the_real_image_converter_on_a_worker_thread(self, manager, services, tmp_path, wait_until) -> None:
        converter = services.plugins.get("image.converter")
        source = tmp_path / "pics" / "photo.png"
        source.parent.mkdir()
        Image.frombytes("RGB", (64, 48), os.urandom(64 * 48 * 3)).save(source)
        options = converter.resolve_options(services, overrides={"format": "jpeg"})
        items = converter.make_items(converter.expand_inputs([source.parent], options), options)
        job = manager.submit(converter, items, options)
        finish(wait_until, job)
        assert job.state is JobState.DONE, [r.message for r in job.items]
        output = job.items[0].result.primary_output
        assert output is not None and output.exists()
        with Image.open(output) as picture:
            assert picture.format == "JPEG" and picture.size == (64, 48)


class TestConcurrency:
    def test_never_runs_more_items_than_the_limit(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 2})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, *"abcdef"), {})
        assert wait_until(lambda: len(script.started) == 2)
        wait_until(lambda: False, timeout=0.25)  # a wrongly started third item would show up by now
        assert len(script.started) == 2 and manager.running_count == 2
        script.gate.set()
        finish(wait_until, job)
        assert script.peak == 2 and job.state is JobState.DONE

    def test_a_new_limit_applies_to_a_queue_that_is_already_running(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, *"abcd"), {})
        assert wait_until(lambda: len(script.started) == 1)
        configure(services, {"app.max_concurrent_jobs": 3})
        assert wait_until(lambda: len(script.started) == 3)
        script.gate.set()
        finish(wait_until, job)
        assert script.peak == 3

    def test_jobs_share_the_limit_and_are_served_in_submission_order(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 2})
        script.held = {ALL}
        first = manager.submit(tool, make_items(tmp_path, "a1", "a2", "a3"), {})
        second = manager.submit(tool, make_items(tmp_path, "b1", "b2"), {})
        assert wait_until(lambda: len(script.started) == 2)
        assert set(script.started) == {"a1", "a2"}
        script.released.add("a1")  # one slot opens: it goes to the next item of the first job, not to the second job
        assert wait_until(lambda: len(script.started) == 3)
        assert script.started[2] == "a3"
        script.gate.set()
        finish(wait_until, first, second)
        assert script.peak == 2

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            ("fifo", ["big", "small", "medium"]),
            ("smallest_first", ["small", "medium", "big"]),
            ("largest_first", ["big", "medium", "small"]),
        ],
    )
    def test_the_queue_mode_decides_which_file_goes_first(self, manager, tool, script, services, tmp_path, wait_until, mode, expected) -> None:
        configure(services, {"app.max_concurrent_jobs": 1, "processing.queue.mode": mode})
        items = make_items(tmp_path, "big", "small", "medium", sizes={"big": 300, "small": 10, "medium": 100})
        job = manager.submit(tool, items, {})
        finish(wait_until, job)
        assert script.started == expected

    def test_worker_threads_get_the_configured_priority_and_do_not_leak_it(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        baseline = os.getpriority(os.PRIO_PROCESS, threading.get_native_id())
        configure(services, {"app.priority": "low"})
        finish(wait_until, manager.submit(tool, make_items(tmp_path, "a"), {}))
        if script.nice["a"] == baseline:
            pytest.skip("this environment does not allow changing thread priorities")
        assert script.nice["a"] == nice_for("low")
        configure(services, {"app.priority": "normal"})
        finish(wait_until, manager.submit(tool, make_items(tmp_path, "b"), {}))
        assert script.nice["b"] == baseline


class TestErrors:
    def test_a_failure_does_not_stop_the_batch_by_default(self, manager, tool, script, tmp_path, wait_until) -> None:
        events = Recorder(manager)
        script.raises["b"] = ToolError("Cannot decode", hint="Check the file", detail="line one\nline two")
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE, ItemState.FAILED, ItemState.DONE]
        assert job.state is JobState.FAILED and job.failed == 1
        failed = job.items[1]
        assert failed.error is not None
        assert (failed.error.message, failed.error.hint, failed.message) == ("Cannot decode", "Check the file", "Cannot decode")
        text = "\n".join(job.log)
        assert "b: FAILED \u2014 Cannot decode" in text and "Hint: Check the file" in text and "line two" in text
        assert any("line two" in line for _, line in events.lines)

    def test_the_stop_policy_cancels_what_has_not_started(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1, "processing.on_error": "stop"})
        script.raises["b"] = ToolError("Disk exploded")
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c", "d"), {})
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE, ItemState.FAILED, ItemState.CANCELLED, ItemState.CANCELLED]
        assert job.items[2].message == "Not started: stopped after an error"
        assert script.started == ["a", "b"] and job.state is JobState.FAILED

    def test_an_unexpected_exception_fails_only_its_item(self, manager, tool, script, tmp_path, wait_until) -> None:
        script.raises["b"] = RuntimeError("boom")
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE, ItemState.FAILED, ItemState.DONE]
        error = job.items[1].error
        assert error is not None and "boom" in error.message and "RuntimeError" in error.detail

    def test_failed_items_are_retried_up_to_the_configured_count(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.retry_count": 2})
        script.fail_times["flaky"] = 2
        job = manager.submit(tool, make_items(tmp_path, "flaky", "steady"), {})
        finish(wait_until, job)
        flaky, steady = job.items
        assert (flaky.state, flaky.attempts, steady.attempts) == (ItemState.DONE, 3, 1)
        assert job.state is JobState.DONE and "retrying" in "\n".join(job.log)
        assert flaky.result is not None and flaky.result.meta["attempt"] == 3

    def test_gives_up_after_the_last_retry(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.retry_count": 1})
        script.fail_times["bad"] = 99
        job = manager.submit(tool, make_items(tmp_path, "bad"), {})
        finish(wait_until, job)
        record = job.items[0]
        assert (record.state, record.attempts, record.message) == (ItemState.FAILED, 2, "bad failed")

    def test_missing_dependencies_are_not_retried(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.retry_count": 3})
        script.raises["x"] = DependencyMissing("FFmpeg is not installed", hint="Install it")
        job = manager.submit(tool, make_items(tmp_path, "x"), {})
        finish(wait_until, job)
        assert job.items[0].attempts == 1 and job.items[0].state is ItemState.FAILED

    def test_error_policy_is_fixed_when_the_job_is_submitted(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1, "processing.on_error": "stop"})
        script.raises["a"] = ToolError("bad")
        script.held = {"a"}
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        configure(services, {"processing.on_error": "continue"})
        script.gate.set()
        finish(wait_until, job)
        assert states(job) == [ItemState.FAILED, ItemState.CANCELLED]


class TestSubmit:
    def test_refuses_batches_over_the_limit(self, manager, tool, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.batch_limit": 2})
        with pytest.raises(ToolError) as caught:
            manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert "3" in caught.value.message and "2" in caught.value.message and "Settings" in caught.value.hint
        assert manager.jobs() == []
        finish(wait_until, manager.submit(tool, make_items(tmp_path, "a", "b"), {}))  # exactly the limit is fine
        configure(services, {"processing.batch_limit": 0})
        finish(wait_until, manager.submit(tool, make_items(tmp_path, *"abcde"), {}))  # 0 means unlimited

    def test_refuses_an_empty_batch(self, manager, tool) -> None:
        with pytest.raises(ToolError, match="Nothing to process"):
            manager.submit(tool, [], {})

    def test_jobs_wait_for_start_queue_when_automatic_start_is_off(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.queue.auto_start": False})
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        wait_until(lambda: False, timeout=0.2)
        assert script.started == [] and job.state is JobState.QUEUED and manager.held
        manager.start_queue()
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE] * 2 and not manager.held
        again = manager.submit(tool, make_items(tmp_path, "c"), {})  # the release is forgotten once the queue is idle
        wait_until(lambda: False, timeout=0.2)
        assert sorted(script.started) == ["a", "b"] and manager.held and not again.finished

    def test_a_held_job_can_be_cancelled(self, manager, tool, script, services, tmp_path) -> None:
        configure(services, {"processing.queue.auto_start": False})
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        manager.cancel(job.id)
        assert job.state is JobState.CANCELLED and states(job) == [ItemState.CANCELLED] * 2
        assert script.started == [] and not manager.held


class TestCancel:
    def test_cancel_stops_the_running_item_and_drops_the_waiting_ones(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.cancel(job.id)
        finish(wait_until, job)
        assert job.state is JobState.CANCELLED and states(job) == [ItemState.CANCELLED] * 3
        assert job.items[1].message == "Cancelled" and script.started == ["a"] and script.active == 0

    def test_cancel_item_only_affects_that_item(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert wait_until(lambda: len(script.started) == 1)
        manager.cancel_item(job.id, 1)  # waiting
        assert job.items[1].state is ItemState.CANCELLED
        script.gate.set()
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE, ItemState.CANCELLED, ItemState.DONE]
        assert job.state is JobState.DONE and script.started == ["a", "c"]

    def test_cancelling_a_running_item_lets_the_rest_continue(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {"a"}
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.cancel_item(job.id, 0)
        finish(wait_until, job)
        assert states(job) == [ItemState.CANCELLED, ItemState.DONE, ItemState.DONE] and job.state is JobState.DONE

    def test_cancel_all_cancels_every_job(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        events = Recorder(manager)
        script.held = {ALL}
        first = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        second = manager.submit(tool, make_items(tmp_path, "c"), {})
        assert wait_until(lambda: len(script.started) == 1)
        manager.cancel_all()
        finish(wait_until, first, second)
        assert first.state is second.state is JobState.CANCELLED
        assert wait_until(lambda: events.idle == 1) and events.activity[-1] == 0

    def test_a_finished_item_stays_done_when_the_cancel_comes_too_late(self, manager, tool, script, tmp_path, wait_until) -> None:
        job = manager.submit(tool, make_items(tmp_path, "a"), {})
        finish(wait_until, job)
        manager.cancel(job.id)  # nothing to cancel any more
        assert job.state is JobState.DONE and not job.cancel_requested


class TestPause:
    def test_pause_blocks_new_items_until_the_job_is_resumed(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.checkpoint_after_gate = False  # the running item does not notice the pause itself
        script.held = {"a"}
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.pause(job.id)
        assert job.state is JobState.PAUSED
        script.gate.set()
        assert wait_until(lambda: job.items[0].state is ItemState.DONE)
        wait_until(lambda: False, timeout=0.25)
        assert script.started == ["a"] and job.state is JobState.PAUSED and job.items[1].state is ItemState.QUEUED
        manager.resume(job.id)
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE] * 3

    def test_pause_freezes_a_running_item_and_its_paused_time_is_not_counted(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {"a"}
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.pause(job.id)
        script.gate.set()
        wait_until(lambda: False, timeout=0.6)  # "a" waits at its next checkpoint
        assert job.items[0].state is ItemState.RUNNING and script.started == ["a"]
        manager.resume(job.id)
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE] * 2
        assert job.items[0].duration < 0.4

    def test_a_paused_job_can_be_cancelled(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.pause(job.id)
        manager.cancel(job.id)
        finish(wait_until, job)
        assert job.state is JobState.CANCELLED and not job.paused

    def test_pause_all_and_resume_all(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.checkpoint_after_gate = False
        script.held = {"a"}
        first = manager.submit(tool, make_items(tmp_path, "a"), {})
        second = manager.submit(tool, make_items(tmp_path, "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.pause_all()
        assert first.state is JobState.PAUSED and second.state is JobState.PAUSED
        script.gate.set()
        assert wait_until(lambda: first.items[0].state is ItemState.DONE)
        wait_until(lambda: False, timeout=0.2)
        assert script.started == ["a"]
        manager.resume_all()
        finish(wait_until, first, second)


class TestRetryCommand:
    def test_retry_runs_only_the_failed_items_again(self, manager, tool, script, tmp_path, wait_until) -> None:
        script.fail_times["b"] = 1
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE, ItemState.FAILED] and job.state is JobState.FAILED
        events = Recorder(manager)
        assert manager.retry(job.id) == 1
        assert not job.finished
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE] * 2 and job.state is JobState.DONE
        assert job.items[1].attempts == 1 and job.items[1].error is None
        assert script.attempts == {"a": 1, "b": 2}
        assert events.kinds().count("job_finished") == 1

    def test_retry_can_pick_items(self, manager, tool, script, tmp_path, wait_until) -> None:
        script.fail_times.update({"a": 1, "b": 1})
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        finish(wait_until, job)
        assert manager.retry(job.id, [1]) == 1
        finish(wait_until, job)
        assert states(job) == [ItemState.FAILED, ItemState.DONE] and job.state is JobState.FAILED
        assert script.attempts == {"a": 1, "b": 2}

    def test_cancelled_items_can_be_retried(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        manager.cancel(job.id)
        finish(wait_until, job)
        script.gate.set()
        assert manager.retry(job.id) == 2
        finish(wait_until, job)
        assert states(job) == [ItemState.DONE] * 2 and job.state is JobState.DONE and not job.cancel_requested

    def test_nothing_to_retry(self, manager, tool, tmp_path, wait_until) -> None:
        job = manager.submit(tool, make_items(tmp_path, "a"), {})
        finish(wait_until, job)
        assert manager.retry(job.id) == 0 and manager.retry(12345) == 0


class TestHistory:
    def test_every_finished_item_is_recorded(self, recording_manager, history, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.raises["b"] = ToolError("bad")
        job = recording_manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        finish(wait_until, job)
        assert history.calls == [(job.id, "a", ItemState.DONE), (job.id, "b", ItemState.FAILED), (job.id, "c", ItemState.DONE)]

    def test_a_retried_item_is_recorded_once_per_final_result(self, recording_manager, history, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"processing.retry_count": 1})
        script.fail_times["a"] = 1
        job = recording_manager.submit(tool, make_items(tmp_path, "a"), {})
        finish(wait_until, job)
        assert history.calls == [(job.id, "a", ItemState.DONE)]

    def test_cancelled_items_are_recorded_only_when_they_had_started(self, recording_manager, history, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        script.held = {ALL}
        job = recording_manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        assert wait_until(lambda: script.started == ["a"])
        recording_manager.cancel(job.id)
        finish(wait_until, job)
        assert history.calls == [(job.id, "a", ItemState.CANCELLED)]

    def test_a_broken_history_never_breaks_the_queue(self, recording_manager, history, tool, tmp_path, wait_until) -> None:
        history.fail = True
        job = recording_manager.submit(tool, make_items(tmp_path, "a", "b"), {})
        finish(wait_until, job)
        assert job.state is JobState.DONE and history.calls == []


class TestShutdown:
    def test_shutdown_cancels_running_items_and_waits_for_them(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 2})
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a", "b", "c"), {})
        assert wait_until(lambda: len(script.started) == 2)
        assert manager.shutdown() is True
        assert script.active == 0
        with pytest.raises(ToolError, match="closing"):
            manager.submit(tool, make_items(tmp_path, "z"), {})
        finish(wait_until, job)  # the outcomes that were already on their way are still processed
        assert states(job) == [ItemState.CANCELLED] * 3 and job.state is JobState.CANCELLED
        configure(services, {"app.max_concurrent_jobs": 4})  # the manager no longer listens

    def test_shutting_down_twice_is_harmless(self, manager) -> None:
        assert manager.shutdown() is True and manager.shutdown() is True


class TestHousekeeping:
    def test_old_finished_jobs_are_forgotten(self, manager, tool, tmp_path, wait_until, monkeypatch) -> None:
        monkeypatch.setattr(jm, "MAX_FINISHED_JOBS", 2)
        events = Recorder(manager)
        jobs = []
        for number in range(4):
            job = manager.submit(tool, make_items(tmp_path, f"f{number}"), {})
            finish(wait_until, job)
            jobs.append(job)
        assert [job.id for job in manager.jobs()] == [jobs[2].id, jobs[3].id]
        assert events.ids("job_removed") == [jobs[0].id, jobs[1].id]

    def test_only_finished_jobs_can_be_removed(self, manager, tool, script, tmp_path, wait_until) -> None:
        script.held = {ALL}
        job = manager.submit(tool, make_items(tmp_path, "a"), {})
        assert wait_until(lambda: script.started == ["a"])
        assert manager.remove(job.id) is False
        script.gate.set()
        finish(wait_until, job)
        assert manager.remove(job.id) is True and manager.job(job.id) is None and manager.remove(job.id) is False

    def test_clear_finished_keeps_the_active_jobs(self, manager, tool, script, services, tmp_path, wait_until) -> None:
        configure(services, {"app.max_concurrent_jobs": 1})
        done = manager.submit(tool, make_items(tmp_path, "a"), {})
        finish(wait_until, done)
        script.held = {ALL}
        active = manager.submit(tool, make_items(tmp_path, "b"), {})
        assert manager.clear_finished() == 1
        assert manager.jobs() == [active] and manager.active_jobs() == [active]
