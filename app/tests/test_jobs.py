from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.errors import DependencyMissing, ToolError
from app.core.jobs import (
    ItemRecord,
    ItemState,
    Job,
    JobQueue,
    JobState,
    describe_error,
    input_size,
)
from app.tools.base import WorkItem

TOOL = SimpleNamespace(name="Fake tool")  # a Job only needs the tool's display name


def make_job(queue: JobQueue, sizes: list[int], tmp_path: Path, *, state: ItemState = ItemState.QUEUED) -> Job:
    """A job whose items are real files of the given sizes."""
    job_id = queue.new_id()
    folder = tmp_path / f"job{job_id}"
    folder.mkdir(parents=True, exist_ok=True)
    records = []
    for index, size in enumerate(sizes):
        path = folder / f"f{index}.bin"
        path.write_bytes(b"x" * size)
        records.append(ItemRecord(index, WorkItem(path), state=state))
    job = Job(job_id, TOOL, {}, records)  # type: ignore[arg-type]
    queue.add(job)
    return job


def order(queue: JobQueue, mode: str) -> list[tuple[int, int]]:
    """(job id, item index) in the order the scheduler hands them out."""
    picked = []
    while (found := queue.next_item(mode)) is not None:
        picked.append((found[0].id, found[1].index))
    return picked


class TestStates:
    def test_only_queued_and_running_items_are_unfinished(self) -> None:
        assert [state for state in ItemState if not state.finished] == [ItemState.QUEUED, ItemState.RUNNING]
        assert [state for state in JobState if state.finished] == [JobState.DONE, JobState.FAILED, JobState.CANCELLED]

    def test_every_state_has_a_label(self) -> None:
        assert all(state.label for state in ItemState) and all(state.label for state in JobState)
        assert JobState.FAILED.label == "Finished with errors"


class TestDescribeError:
    def test_tool_errors_keep_their_wording(self) -> None:
        info = describe_error(ToolError("Bad file", hint="Try another", detail="line 1\nline 2"))
        assert (info.message, info.hint, info.detail) == ("Bad file", "Try another", "line 1\nline 2")
        assert str(info) == "Bad file"
        assert describe_error(DependencyMissing("No FFmpeg", "Install it")).hint == "Install it"

    def test_common_operating_system_errors_are_explained(self) -> None:
        assert describe_error(MemoryError()).message.startswith("Not enough memory")
        assert describe_error(PermissionError(errno.EACCES, "Permission denied", "/out/a.png")).message == "Permission denied: /out/a.png"
        assert describe_error(FileNotFoundError(errno.ENOENT, "No such file", "/in/a.png")).message == "File not found: /in/a.png"
        assert describe_error(OSError(errno.ENOSPC, "No space left on device")).message == "The disk is full"
        assert describe_error(OSError(errno.EROFS, "Read-only file system")).message == "The output location is read-only"
        assert describe_error(OSError(errno.ENAMETOOLONG, "File name too long")).hint == "Use a shorter naming template."
        assert describe_error(OSError(errno.EIO, "Input/output error", "/disk/x")).message == "Input/output error: /disk/x"

    def test_an_unexpected_exception_is_reported_with_a_traceback_for_the_log(self) -> None:
        def explode() -> None:
            raise RuntimeError("boom")

        try:
            explode()
        except RuntimeError as exc:
            info = describe_error(exc)
        assert info.message == "Unexpected error (RuntimeError): boom"
        assert "bug" in info.hint
        assert "explode" in info.detail and info.detail.splitlines()[-1] == "RuntimeError: boom"
        assert len(info.detail.splitlines()) <= 14


class TestJobCounters:
    def test_a_new_job_counts_its_items_and_queues_the_waiting_ones(self, tmp_path: Path) -> None:
        queue = JobQueue()
        job = make_job(queue, [1, 2, 3], tmp_path)
        assert (job.total, job.waiting, job.running, job.progress) == (3, 3, 0, 0.0)
        assert list(job.pending) == [0, 1, 2] and job.title == "Fake tool" and job.state is JobState.QUEUED
        assert job.summary() == "3 waiting"

    def test_progress_combines_finished_and_running_items(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1, 1, 1, 1], tmp_path)
        first, second = job.items[0], job.items[1]
        job.set_state(first, ItemState.RUNNING)
        job.set_state(second, ItemState.RUNNING)
        job.set_fraction(first, 0.5)
        job.set_fraction(second, 0.25)
        assert job.progress == pytest.approx((0.5 + 0.25) / 4)
        job.set_state(first, ItemState.DONE)
        assert job.progress == pytest.approx((1 + 0.25) / 4)
        job.set_state(second, ItemState.FAILED)  # a failed item is settled too, the bar must be able to reach 100%
        assert job.progress == pytest.approx(2 / 4)
        assert job.summary() == "1 done \u00b7 1 failed \u00b7 2 waiting"

    def test_fractions_are_clamped_and_ignored_for_items_that_are_not_running(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1, 1], tmp_path)
        item = job.items[0]
        job.set_fraction(item, 0.7)  # waiting: remembered on the item but not counted
        assert job.progress == 0.0
        job.set_state(item, ItemState.RUNNING)
        assert item.fraction == 0.0  # starting resets it
        job.set_fraction(item, 7)
        assert item.fraction == 1.0 and job.progress == pytest.approx(0.5)
        job.set_fraction(item, -3)
        assert item.fraction == 0.0 and job.progress == 0.0

    def test_progress_of_a_job_without_items_follows_its_state(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [], tmp_path)
        assert job.progress == 0.0
        job.state = JobState.DONE
        assert job.progress == 1.0 and job.summary() == "empty"

    def test_requeueing_resets_the_item_and_puts_it_in_line(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1, 1, 1], tmp_path)
        item = job.next_waiting("fifo")
        job.set_state(item, ItemState.RUNNING)
        job.set_fraction(item, 0.9)
        job.set_state(item, ItemState.FAILED)
        item.error = describe_error(ToolError("x"))
        job.requeue(item)
        assert item.state is ItemState.QUEUED and item.error is None and item.fraction == 0.0
        assert list(job.pending) == [1, 2, 0]  # at the back by default

        second = job.next_waiting("fifo")
        job.set_state(second, ItemState.RUNNING)
        job.requeue(second, front=True)
        assert list(job.pending) == [1, 2, 0]
        third = job.next_waiting("fifo")
        job.set_state(third, ItemState.RUNNING)
        job.requeue(third)
        assert list(job.pending) == [2, 0, 1]
        assert job.counts[ItemState.QUEUED] == 3 and job.counts[ItemState.RUNNING] == 0 and job.progress == 0.0

    def test_cancelling_the_waiting_items(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1, 1, 1], tmp_path)
        running = job.next_waiting("fifo")
        job.set_state(running, ItemState.RUNNING)
        assert len(job.cancel_waiting("Stopped after an error")) == 2
        assert not job.pending and job.counts[ItemState.CANCELLED] == 2 and job.counts[ItemState.QUEUED] == 0
        assert {record.message for record in job.items if record.state is ItemState.CANCELLED} == {"Stopped after an error"}
        assert job.cancel_waiting("again") == []

    def test_outputs_are_collected_in_item_order(self, tmp_path: Path) -> None:
        from app.tools.base import ItemResult

        job = make_job(JobQueue(), [1, 1, 1], tmp_path)
        job.items[2].result = ItemResult(outputs=[tmp_path / "c.png"])
        job.items[0].result = ItemResult(outputs=[tmp_path / "a.png", tmp_path / "a2.png"])
        assert job.outputs == [tmp_path / "a.png", tmp_path / "a2.png", tmp_path / "c.png"]
        assert job.items[1].outputs == []

    def test_a_job_is_runnable_only_when_it_has_waiting_items_and_is_not_held(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1], tmp_path)
        assert job.runnable
        job.paused = True
        assert not job.runnable
        job.paused = False
        job.cancel_requested = True
        assert not job.runnable
        job.cancel_requested = False
        job.state = JobState.DONE
        assert not job.runnable

    def test_duration_runs_until_the_job_finishes(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1], tmp_path)
        assert job.duration == 0.0
        job.started_at, job.finished_at = 100.0, 112.5
        assert job.duration == 12.5


class TestInputSize:
    def test_sizes_are_summed_over_all_sources_and_cached(self, tmp_path: Path) -> None:
        (tmp_path / "a").write_bytes(b"1234")
        (tmp_path / "b").write_bytes(b"12")
        record = ItemRecord(0, WorkItem(tmp_path / "a", extra={"sources": [str(tmp_path / "a"), str(tmp_path / "b"), str(tmp_path / "gone")]}))
        assert input_size(record) == 6
        (tmp_path / "a").write_bytes(b"x" * 100)
        assert input_size(record) == 6  # measured once

    def test_a_missing_file_or_no_file_counts_as_zero(self, tmp_path: Path) -> None:
        assert input_size(ItemRecord(0, WorkItem(tmp_path / "missing"))) == 0
        assert input_size(ItemRecord(0, WorkItem())) == 0


class TestQueueOrder:
    def test_fifo_finishes_one_job_before_the_next(self, tmp_path: Path) -> None:
        queue = JobQueue()
        first = make_job(queue, [5, 1], tmp_path)
        second = make_job(queue, [3], tmp_path)
        assert order(queue, "fifo") == [(first.id, 0), (first.id, 1), (second.id, 0)]

    def test_smallest_first_compares_the_files_of_every_job(self, tmp_path: Path) -> None:
        queue = JobQueue()
        first = make_job(queue, [50, 10], tmp_path)
        second = make_job(queue, [30, 5], tmp_path)
        assert order(queue, "smallest_first") == [(second.id, 1), (first.id, 1), (second.id, 0), (first.id, 0)]

    def test_largest_first(self, tmp_path: Path) -> None:
        queue = JobQueue()
        first = make_job(queue, [50, 10], tmp_path)
        second = make_job(queue, [30, 60], tmp_path)
        assert order(queue, "largest_first") == [(second.id, 1), (first.id, 0), (second.id, 0), (first.id, 1)]

    def test_equal_sizes_keep_submission_order(self, tmp_path: Path) -> None:
        queue = JobQueue()
        first = make_job(queue, [7, 7], tmp_path)
        second = make_job(queue, [7], tmp_path)
        assert order(queue, "smallest_first") == [(first.id, 0), (first.id, 1), (second.id, 0)]
        queue2 = JobQueue()
        a = make_job(queue2, [7, 7], tmp_path / "other")
        assert order(queue2, "largest_first") == [(a.id, 0), (a.id, 1)]

    def test_the_mode_can_change_between_picks(self, tmp_path: Path) -> None:
        queue = JobQueue()
        job = make_job(queue, [30, 10, 20, 40], tmp_path)
        assert queue.next_item("smallest_first")[1].index == 1  # type: ignore[index]
        assert queue.next_item("largest_first")[1].index == 3  # type: ignore[index]
        assert queue.next_item("fifo")[1].index == 0  # type: ignore[index]
        assert queue.next_item("fifo")[1].index == 2  # type: ignore[index]
        assert queue.next_item("fifo") is None and not job.pending

    def test_an_unknown_mode_falls_back_to_fifo(self, tmp_path: Path) -> None:
        queue = JobQueue()
        make_job(queue, [9, 1], tmp_path)
        assert order(queue, "whatever") == [(1, 0), (1, 1)]

    def test_paused_cancelled_and_finished_jobs_are_passed_over(self, tmp_path: Path) -> None:
        queue = JobQueue()
        paused = make_job(queue, [1], tmp_path)
        cancelled = make_job(queue, [1], tmp_path)
        finished = make_job(queue, [1], tmp_path)
        open_job = make_job(queue, [1], tmp_path)
        paused.paused = True
        cancelled.cancel_requested = True
        finished.state = JobState.DONE
        assert order(queue, "fifo") == [(open_job.id, 0)]
        assert queue.next_item("fifo") is None
        paused.paused = False
        assert order(queue, "fifo") == [(paused.id, 0)]

    def test_retried_items_are_started_again(self, tmp_path: Path) -> None:
        queue = JobQueue()
        job = make_job(queue, [1, 1], tmp_path)
        first = queue.next_item("fifo")[1]  # type: ignore[index]
        job.set_state(first, ItemState.RUNNING)
        job.set_state(first, ItemState.FAILED)
        job.requeue(first)
        assert order(queue, "fifo") == [(job.id, 1), (job.id, 0)]

    def test_requeued_item_reenters_size_based_order(self, tmp_path: Path) -> None:
        job = make_job(JobQueue(), [1, 100, 50], tmp_path)
        first = job.next_waiting("smallest_first")
        job.set_state(first, ItemState.RUNNING)
        job.set_state(first, ItemState.FAILED)
        job.requeue(first)

        assert job.next_waiting("smallest_first") is first


class TestQueueBookkeeping:
    def test_jobs_are_listed_in_submission_order_and_can_be_removed(self, tmp_path: Path) -> None:
        queue = JobQueue()
        jobs = [make_job(queue, [1], tmp_path) for _ in range(3)]
        assert [job.id for job in queue] == [1, 2, 3] and len(queue) == 3 and queue.get(2) is jobs[1]
        assert queue.remove(2) is jobs[1] and queue.get(2) is None and queue.remove(2) is None
        assert [job.id for job in queue] == [1, 3]

    def test_iterating_is_safe_while_jobs_are_removed(self, tmp_path: Path) -> None:
        queue = JobQueue()
        for _ in range(3):
            make_job(queue, [1], tmp_path)
        for job in queue:
            queue.remove(job.id)
        assert len(queue) == 0

    def test_the_oldest_finished_jobs_are_pruned_first(self, tmp_path: Path) -> None:
        queue = JobQueue()
        jobs = [make_job(queue, [1], tmp_path) for _ in range(5)]
        for job in (jobs[0], jobs[2], jobs[3]):
            job.state = JobState.DONE
        assert [job.id for job in queue.unfinished()] == [2, 5] and [job.id for job in queue.finished()] == [1, 3, 4]
        assert queue.prune(keep=2) == [1]
        assert [job.id for job in queue] == [2, 3, 4, 5]
        assert queue.prune(keep=5) == []
        assert queue.prune(keep=0) == [3, 4]
        assert [job.id for job in queue] == [2, 5]
