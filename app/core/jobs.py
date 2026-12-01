"""Jobs, items and the queue rules, without Qt and without threads.

A *job* is one submission of a tool (one drop of files, one click on "Start"); it consists of
*items* (usually one per input file) that are processed independently. This module only holds
state and makes scheduling decisions, so the rules (queue order, counters, error wording) can
be tested on their own. :class:`~app.core.job_manager.JobManager` owns the threads and calls
into this module from the GUI thread only, which is why nothing here needs a lock.
"""

from __future__ import annotations

import errno
import itertools
import time
import traceback
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.errors import ToolError

if TYPE_CHECKING:
    from app.core.control import JobControl
    from app.tools.base import BatchTool, ItemResult, WorkItem

JOB_LOG_LINES = 5000  # oldest lines are dropped beyond this, so a huge batch cannot grow without bound
QUEUE_MODES = ("fifo", "smallest_first", "largest_first")


class ItemState(StrEnum):
    """Where one work item stands."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def finished(self) -> bool:
        """True once the item will not change any more (unless it is retried)."""
        return self not in (ItemState.QUEUED, ItemState.RUNNING)

    @property
    def label(self) -> str:
        """Short human readable name."""
        return _ITEM_LABELS[self]


class JobState(StrEnum):
    """Where a whole job stands."""

    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"        # finished, but at least one item failed
    CANCELLED = "cancelled"

    @property
    def finished(self) -> bool:
        return self in (JobState.DONE, JobState.FAILED, JobState.CANCELLED)

    @property
    def label(self) -> str:
        return _JOB_LABELS[self]


_ITEM_LABELS = {
    ItemState.QUEUED: "Waiting",
    ItemState.RUNNING: "Running",
    ItemState.DONE: "Done",
    ItemState.SKIPPED: "Skipped",
    ItemState.FAILED: "Failed",
    ItemState.CANCELLED: "Cancelled",
}
_JOB_LABELS = {
    JobState.QUEUED: "Waiting",
    JobState.RUNNING: "Running",
    JobState.PAUSED: "Paused",
    JobState.DONE: "Done",
    JobState.FAILED: "Finished with errors",
    JobState.CANCELLED: "Cancelled",
}


# --------------------------------------------------------------------------- errors
@dataclass(frozen=True, slots=True)
class ErrorInfo:
    """Why an item failed: a one-line ``message``, what to try (``hint``) and technical ``detail``."""

    message: str
    hint: str = ""
    detail: str = ""

    def __str__(self) -> str:
        return self.message


def _where(exc: OSError) -> str:
    return f": {exc.filename}" if exc.filename else ""


def describe_error(exc: BaseException) -> ErrorInfo:
    """Turn any exception raised by a tool into wording that helps the user.

    :class:`ToolError` already carries user-facing text. Common operating system errors get a
    plain explanation; anything else is reported as an unexpected error with a short traceback
    in ``detail`` (the job log shows it, the toast does not).
    """
    if isinstance(exc, ToolError):
        return ErrorInfo(exc.message, exc.hint, exc.detail)
    if isinstance(exc, MemoryError):
        return ErrorInfo(
            "Not enough memory to process this file",
            "Close other programs, lower 'Maximum concurrent jobs' in Settings, or use smaller output sizes.",
        )
    if isinstance(exc, PermissionError):
        return ErrorInfo(f"Permission denied{_where(exc)}", "Check that you may read the file and write to the output folder.")
    if isinstance(exc, FileNotFoundError):
        return ErrorInfo(f"File not found{_where(exc)}", "It may have been moved or deleted after it was added.")
    if isinstance(exc, OSError):
        if exc.errno == errno.ENOSPC:
            return ErrorInfo("The disk is full", "Free some space or choose another output folder.")
        if exc.errno == errno.EROFS:
            return ErrorInfo("The output location is read-only", "Choose another output folder.")
        if exc.errno == errno.ENAMETOOLONG:
            return ErrorInfo("The output file name is too long", "Use a shorter naming template.")
        return ErrorInfo(f"{exc.strerror or exc}{_where(exc)}")
    return ErrorInfo(
        f"Unexpected error ({type(exc).__name__}): {exc}",
        "This is probably a bug. The details are in the job log.",
        _traceback_tail(exc),
    )


def _traceback_tail(exc: BaseException, lines: int = 14) -> str:
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    return "\n".join(text.splitlines()[-lines:])


# --------------------------------------------------------------------------- items and jobs
@dataclass(eq=False, slots=True)
class ItemRecord:
    """One work item of a job together with everything known about its run."""

    index: int
    work: WorkItem
    state: ItemState = ItemState.QUEUED
    fraction: float = 0.0
    message: str = ""
    result: ItemResult | None = None
    error: ErrorInfo | None = None
    attempts: int = 0
    started_at: float | None = None      # wall clock (time.time) of the latest start
    finished_at: float | None = None
    duration: float = 0.0                # seconds of processing, paused time excluded
    control: JobControl | None = None    # only while running
    size: int | None = None              # input bytes, measured on demand (see input_size)

    @property
    def name(self) -> str:
        return self.work.name

    @property
    def outputs(self) -> list[Path]:
        return list(self.result.outputs) if self.result else []


def input_size(record: ItemRecord) -> int:
    """Total size of the item's input files in bytes (cached; unreadable files count as 0)."""
    if record.size is None:
        total = 0
        for path in record.work.sources:
            try:
                total += path.stat().st_size
            except OSError:
                pass
        record.size = total
    return record.size


@dataclass(eq=False, slots=True)
class Job:
    """A submitted batch. Counters are kept up to date by :meth:`set_state` / :meth:`set_fraction`."""

    id: int
    tool: BatchTool
    options: dict[str, Any]
    items: list[ItemRecord] = field(repr=False)
    title: str = ""
    preset: str = ""
    on_error: str = "continue"
    retries: int = 0                     # automatic retries per item
    state: JobState = JobState.QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    paused: bool = False
    cancel_requested: bool = False
    pending: deque[int] = field(default_factory=deque, repr=False)
    log: deque[str] = field(default_factory=lambda: deque(maxlen=JOB_LOG_LINES), repr=False)
    counts: dict[ItemState, int] = field(default_factory=dict, repr=False)
    _running_fraction: float = field(default=0.0, init=False, repr=False)
    _sorted_for: str = field(default="fifo", init=False, repr=False)

    def __post_init__(self) -> None:
        self.counts = {state: 0 for state in ItemState}
        for record in self.items:
            self.counts[record.state] += 1
        self.pending = deque(record.index for record in self.items if record.state is ItemState.QUEUED)
        if not self.title:
            self.title = self.tool.name

    # ----- derived values
    @property
    def total(self) -> int:
        return len(self.items)

    @property
    def finished(self) -> bool:
        return self.state.finished

    @property
    def running(self) -> int:
        return self.counts[ItemState.RUNNING]

    @property
    def waiting(self) -> int:
        return self.counts[ItemState.QUEUED]

    @property
    def failed(self) -> int:
        return self.counts[ItemState.FAILED]

    @property
    def progress(self) -> float:
        """Overall progress 0..1: finished items count fully, running ones by their own progress."""
        if not self.items:
            return 1.0 if self.finished else 0.0
        settled = self.total - self.counts[ItemState.QUEUED] - self.counts[ItemState.RUNNING]
        return min(1.0, (settled + max(0.0, self._running_fraction)) / self.total)

    @property
    def runnable(self) -> bool:
        """True when the scheduler may start another item of this job."""
        return bool(self.pending) and not self.paused and not self.cancel_requested and not self.finished

    @property
    def duration(self) -> float:
        """Wall-clock seconds since the job started (to the end once finished)."""
        if self.started_at is None:
            return 0.0
        return (self.finished_at or time.time()) - self.started_at

    @property
    def outputs(self) -> list[Path]:
        """Every output of every finished item, in item order."""
        return [path for record in self.items for path in record.outputs]

    def summary(self) -> str:
        """``"12 done · 2 failed"``-style text for the jobs list."""
        names = (
            (ItemState.DONE, "done"), (ItemState.SKIPPED, "skipped"), (ItemState.FAILED, "failed"),
            (ItemState.CANCELLED, "cancelled"), (ItemState.RUNNING, "running"), (ItemState.QUEUED, "waiting"),
        )
        parts = [f"{self.counts[state]:,} {word}" for state, word in names if self.counts[state]]
        return " \u00b7 ".join(parts) if parts else "empty"

    # ----- mutation (GUI thread only)
    def set_state(self, record: ItemRecord, state: ItemState) -> None:
        """Move ``record`` to ``state`` and keep the counters consistent."""
        if record.state is state:
            return
        if record.state is ItemState.RUNNING:
            self._running_fraction -= record.fraction
        self.counts[record.state] -= 1
        self.counts[state] += 1
        record.state = state
        if state in (ItemState.RUNNING, ItemState.QUEUED):
            record.fraction = 0.0

    def set_fraction(self, record: ItemRecord, fraction: float) -> None:
        """Update the progress of a running item (0..1)."""
        fraction = min(1.0, max(0.0, fraction))
        if record.state is ItemState.RUNNING:
            self._running_fraction += fraction - record.fraction
        record.fraction = fraction

    def requeue(self, record: ItemRecord, *, front: bool = False) -> None:
        """Put ``record`` back into the waiting line."""
        self.set_state(record, ItemState.QUEUED)
        record.error = None
        record.result = None
        record.message = ""
        (self.pending.appendleft if front else self.pending.append)(record.index)
        if self._sorted_for != "fifo":
            self._sorted_for = ""

    def cancel_waiting(self, message: str) -> list[ItemRecord]:
        """Mark every waiting item cancelled and return them."""
        cancelled: list[ItemRecord] = []
        while self.pending:
            record = self.items[self.pending.popleft()]
            self.set_state(record, ItemState.CANCELLED)
            record.message = message
            cancelled.append(record)
        return cancelled

    def next_waiting(self, mode: str) -> ItemRecord:
        """Remove and return the next waiting item (``pending`` must not be empty)."""
        self.sort_pending(mode)
        return self.items[self.pending.popleft()]

    def peek_waiting(self, mode: str) -> ItemRecord:
        self.sort_pending(mode)
        return self.items[self.pending[0]]

    def sort_pending(self, mode: str) -> None:
        """Order the waiting items for ``mode`` (done once per mode change, not per pick)."""
        if self._sorted_for == mode:
            return
        if mode == "fifo":
            ordered = sorted(self.pending)
        else:
            sign = -1 if mode == "largest_first" else 1
            ordered = sorted(self.pending, key=lambda index: (sign * input_size(self.items[index]), index))
        self.pending = deque(ordered)
        self._sorted_for = mode


class JobQueue:
    """All known jobs, in submission order, and the rule that picks the next item to start."""

    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._ids = itertools.count(1)

    def new_id(self) -> int:
        return next(self._ids)

    def add(self, job: Job) -> None:
        self._jobs[job.id] = job

    def get(self, job_id: int) -> Job | None:
        return self._jobs.get(job_id)

    def remove(self, job_id: int) -> Job | None:
        return self._jobs.pop(job_id, None)

    def __iter__(self) -> Iterator[Job]:
        return iter(list(self._jobs.values()))

    def __len__(self) -> int:
        return len(self._jobs)

    def unfinished(self) -> list[Job]:
        return [job for job in self._jobs.values() if not job.finished]

    def finished(self) -> list[Job]:
        return [job for job in self._jobs.values() if job.finished]

    def next_item(self, mode: str = "fifo") -> tuple[Job, ItemRecord] | None:
        """The item to start next, or ``None``.

        ``fifo`` serves jobs in submission order. The size based modes compare the next waiting
        item of every runnable job, so the smallest (or largest) file of the whole queue goes
        first even when it belongs to a later job.
        """
        if mode not in QUEUE_MODES:
            mode = "fifo"
        candidates = [job for job in self._jobs.values() if job.runnable]
        if not candidates:
            return None
        if mode == "fifo":
            job = candidates[0]
        else:
            sign = -1 if mode == "largest_first" else 1
            job = min(candidates, key=lambda j: (sign * input_size(j.peek_waiting(mode)), j.id))
        return job, job.next_waiting(mode)

    def prune(self, keep: int) -> list[int]:
        """Forget the oldest finished jobs beyond ``keep``; returns the removed ids."""
        finished = self.finished()
        removed = [job.id for job in finished[: max(0, len(finished) - keep)]]
        for job_id in removed:
            del self._jobs[job_id]
        return removed
