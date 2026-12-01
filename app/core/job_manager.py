"""Runs tools in the background.

The manager lives in the GUI thread. It decides what runs next (see :mod:`app.core.jobs`),
hands each item to a worker thread and turns what comes back into Qt signals for the interface.

Workers never touch job state. While they run they only drop progress and log lines into a
mailbox that the manager polls ten times a second; when they end they send one signal with the
outcome. A batch of thousands of files therefore cannot flood the event loop, and the interface
always shows the latest progress without any locking in the job model.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QRunnable, QThreadPool, QTimer, Signal, Slot

from app.core.control import JobControl
from app.core.errors import Cancelled, DependencyMissing, ToolError
from app.core.formatting import human_duration
from app.core.jobs import ErrorInfo, ItemRecord, ItemState, Job, JobQueue, JobState, describe_error
from app.engines.process import apply_thread_priority
from app.tools.base import RunContext

if TYPE_CHECKING:
    from app.core.services import Services
    from app.tools.base import BatchTool, ItemResult, WorkItem

log = logging.getLogger(__name__)

POLL_INTERVAL_MS = 100       # how often progress and log lines reach the interface
MAX_FINISHED_JOBS = 200      # older finished jobs are forgotten (the history keeps them)
SHUTDOWN_WAIT_MS = 5000
MAX_MAILBOX_LINES = 10_000


class _Mailbox:
    """What one worker thread tells the GUI thread while it runs; the GUI thread polls it."""

    __slots__ = ("_lines", "_lock", "_progress")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._progress: tuple[float, str] | None = None
        self._lines: list[str] = []

    def post_progress(self, fraction: float, message: str) -> None:
        with self._lock:
            self._progress = (fraction, message)

    def post_log(self, line: str) -> None:
        with self._lock:
            if len(self._lines) < MAX_MAILBOX_LINES:
                self._lines.append(line)

    def take(self) -> tuple[tuple[float, str] | None, list[str]]:
        """The latest progress (``None`` if unchanged) and every log line since the last call."""
        with self._lock:
            progress, lines = self._progress, self._lines
            self._progress, self._lines = None, []
        return progress, lines


@dataclass(frozen=True, slots=True)
class _Outcome:
    """How a worker ended: the single message that crosses from the worker to the GUI thread."""

    state: ItemState
    result: ItemResult | None = None
    error: ErrorInfo | None = None
    duration: float = 0.0
    retryable: bool = False


class _WorkerSignals(QObject):
    finished = Signal(int, int, object)  # job id, item index, _Outcome


class _ItemRunnable(QRunnable):
    """Runs one work item on a pool thread and always reports an outcome, whatever happens."""

    def __init__(
        self,
        signals: _WorkerSignals,
        job_id: int,
        index: int,
        tool: BatchTool,
        work: WorkItem,
        options: Mapping[str, Any],
        services: Services,
        control: JobControl,
        mailbox: _Mailbox,
        priority: str,
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._signals = signals
        self._job_id = job_id
        self._index = index
        self._tool = tool
        self._work = work
        self._options = options
        self._services = services
        self._control = control
        self._mailbox = mailbox
        self._priority = priority

    def run(self) -> None:
        started = time.perf_counter()
        outcome = _Outcome(ItemState.FAILED, error=ErrorInfo("The worker stopped unexpectedly", "See the application log for details."))
        ctx = RunContext(
            self._services,
            self._control,
            on_progress=self._mailbox.post_progress,
            on_log=self._mailbox.post_log,
            label=self._work.name,
        )
        try:
            apply_thread_priority(self._priority)
            self._control.check()
            result = self._tool.run_item(self._work, self._options, ctx)
            outcome = _Outcome(ItemState.SKIPPED if result.skipped else ItemState.DONE, result=result)
        except Cancelled:
            outcome = _Outcome(ItemState.CANCELLED)
        except Exception as exc:  # a tool must never take the worker thread (and the queue) down
            if not isinstance(exc, ToolError):
                log.exception("Unexpected error in %s while processing %s", self._tool.id, self._work.name)
            outcome = _Outcome(ItemState.FAILED, error=describe_error(exc), retryable=not isinstance(exc, DependencyMissing))
        finally:
            try:
                ctx.cleanup()
            except Exception:
                log.warning("Could not remove the temporary files of %s", self._work.name, exc_info=True)
            duration = max(0.0, time.perf_counter() - started - self._control.paused_seconds())
            with contextlib.suppress(RuntimeError):  # the manager was destroyed during shutdown
                self._signals.finished.emit(self._job_id, self._index, replace(outcome, duration=duration))


class JobManager(QObject):
    """Queue, scheduler and runner for tool jobs. Create and use it from the GUI thread only.

    Concurrency (``app.max_concurrent_jobs``), the order of the queue (``processing.queue.mode``),
    holding jobs until "Start queue" (``processing.queue.auto_start``), retries and the
    behaviour on errors are read from the configuration, so changes apply without a restart.
    """

    job_added = Signal(int)
    job_changed = Signal(int)            # state changes at once, counters and progress at most ~10 times per second
    job_finished = Signal(int)
    job_removed = Signal(int)
    item_changed = Signal(int, int)      # job id, item index: state or progress changed
    item_finished = Signal(int, int)
    log_added = Signal(int, str)         # job id, formatted line
    activity_changed = Signal(int)       # number of unfinished jobs
    queue_idle = Signal()                # the last unfinished job finished
    _wake = Signal()

    def __init__(self, services: Services, parent: QObject | None = None, *, history: Any = None) -> None:
        super().__init__(parent)
        self._services = services
        self._config = services.config
        self._history = history if history is not None else services.history
        self._queue = JobQueue()
        self._running = 0
        self._mailboxes: dict[tuple[int, int], _Mailbox] = {}
        self._dirty: set[int] = set()  # jobs whose counters changed; announced by the next poll tick
        self._start_requested = False
        self._shutting_down = False
        self._activity = 0
        self._was_active = False

        self._pool = QThreadPool(self)
        self._pool.setExpiryTimeout(0)  # a fresh thread per item, so a lowered priority never leaks into the next one
        self._pool.setMaxThreadCount(self._concurrency())
        self._signals = _WorkerSignals(self)
        self._signals.finished.connect(self._on_done)
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_INTERVAL_MS)
        self._poll.timeout.connect(self._poll_mailboxes)
        self._wake.connect(self._pump)
        self._unsubscribe: Callable[[], None] | None = self._config.subscribe(self._on_config)

    # ------------------------------------------------------------------ queries
    def job(self, job_id: int) -> Job | None:
        return self._queue.get(job_id)

    def jobs(self) -> list[Job]:
        """Every known job, oldest first."""
        return list(self._queue)

    def active_jobs(self) -> list[Job]:
        """Jobs that are waiting, running or paused."""
        return self._queue.unfinished()

    @property
    def running_count(self) -> int:
        """Items being processed right now."""
        return self._running

    @property
    def held(self) -> bool:
        """True while jobs wait for :meth:`start_queue` because automatic start is off."""
        return not self._released() and any(job.waiting for job in self._queue.unfinished())

    # ------------------------------------------------------------------ commands
    def submit(
        self,
        tool: BatchTool,
        items: Sequence[WorkItem],
        options: Mapping[str, Any],
        *,
        title: str = "",
        preset: str = "",
    ) -> Job:
        """Queue ``items`` for ``tool``. ``options`` must already be resolved and validated."""
        if self._shutting_down:
            raise ToolError("The application is closing", hint="Wait until it has restarted.")
        if not items:
            raise ToolError("Nothing to process", hint="Add some files first.")
        limit = int(self._config.get("processing", "batch_limit", 0) or 0)
        if limit and len(items) > limit:
            raise ToolError(
                f"Too many files: {len(items):,} (the limit is {limit:,})",
                hint="Process the files in smaller batches or raise 'Batch size limit' in Settings \u2192 Processing.",
            )
        job = Job(
            self._queue.new_id(),
            tool,
            dict(options),
            [ItemRecord(index, item) for index, item in enumerate(items)],
            title=title,
            preset=preset,
            on_error=str(self._config.get("processing", "on_error", "continue")),
            retries=int(self._config.get("processing", "retry_count", 0) or 0),
        )
        self._queue.add(job)
        self._log(job, f"Queued {job.total:,} item(s) for {tool.name}" + (f" with preset '{preset}'" if preset else ""))
        log.info("Job %d queued: %s, %d item(s)", job.id, tool.id, job.total)
        self.job_added.emit(job.id)
        self._emit_activity()
        self._pump()
        return job

    def start_queue(self) -> None:
        """Release jobs that were held back because automatic start is off."""
        self._start_requested = True
        self._pump()

    def cancel(self, job_id: int) -> None:
        """Cancel a job: waiting items are dropped, running ones are stopped (processes are terminated)."""
        job = self._queue.get(job_id)
        if job is None or job.finished:
            return
        job.cancel_requested = True
        job.paused = False
        for record in job.items:
            if record.state is ItemState.RUNNING and record.control is not None:
                record.control.cancel()
        dropped = job.cancel_waiting("Cancelled")
        self._log(job, "Cancelled" + (f" ({len(dropped):,} item(s) had not started)" if dropped else ""))
        for record in dropped:
            self.item_changed.emit(job.id, record.index)
        self._refresh(job)
        self._pump()

    def cancel_all(self) -> None:
        for job in self._queue.unfinished():
            self.cancel(job.id)

    def cancel_item(self, job_id: int, index: int) -> None:
        """Cancel one item of a job (the rest of the job carries on)."""
        job = self._queue.get(job_id)
        if job is None or not 0 <= index < job.total:
            return
        record = job.items[index]
        if record.state is ItemState.QUEUED:
            with contextlib.suppress(ValueError):
                job.pending.remove(index)
            job.set_state(record, ItemState.CANCELLED)
            record.message = "Cancelled"
            self._log(job, f"{record.name}: cancelled")
            self.item_changed.emit(job.id, index)
            self._refresh(job)
            self._pump()
        elif record.state is ItemState.RUNNING and record.control is not None:
            record.control.cancel()

    def pause(self, job_id: int) -> None:
        """Stop starting new items of the job and freeze the running ones (external programs get SIGSTOP)."""
        job = self._queue.get(job_id)
        if job is None or job.finished or job.paused:
            return
        job.paused = True
        for record in job.items:
            if record.state is ItemState.RUNNING and record.control is not None:
                record.control.pause()
        self._log(job, "Paused")
        self._refresh(job)

    def resume(self, job_id: int) -> None:
        job = self._queue.get(job_id)
        if job is None or not job.paused:
            return
        job.paused = False
        for record in job.items:
            if record.state is ItemState.RUNNING and record.control is not None:
                record.control.resume()
        self._log(job, "Resumed")
        self._refresh(job)
        self._pump()

    def pause_all(self) -> None:
        for job in self._queue.unfinished():
            self.pause(job.id)

    def resume_all(self) -> None:
        for job in self._queue.unfinished():
            self.resume(job.id)

    def retry(self, job_id: int, indexes: Iterable[int] | None = None) -> int:
        """Run failed and cancelled items of ``job_id`` again (only ``indexes`` when given); returns how many."""
        job = self._queue.get(job_id)
        if job is None or self._shutting_down:
            return 0
        wanted = None if indexes is None else set(indexes)
        records = [
            record for record in job.items
            if record.state in (ItemState.FAILED, ItemState.CANCELLED) and (wanted is None or record.index in wanted)
        ]
        if not records:
            return 0
        was_finished = job.finished
        job.cancel_requested = False
        for record in records:
            job.requeue(record)
            record.attempts = 0
            record.finished_at = None
        if was_finished:
            job.finished_at = None
            job.started_at = None
        self._log(job, f"Retrying {len(records):,} item(s)")
        for record in records:
            self.item_changed.emit(job.id, record.index)
        self._refresh(job)
        self._emit_activity()
        self._pump()
        return len(records)

    def remove(self, job_id: int) -> bool:
        """Forget a finished job. Running and waiting jobs must be cancelled first."""
        job = self._queue.get(job_id)
        if job is None or not job.finished:
            return False
        self._queue.remove(job_id)
        self.job_removed.emit(job_id)
        return True

    def clear_finished(self) -> int:
        removed = 0
        for job in self._queue.finished():
            removed += self.remove(job.id)
        return removed

    def shutdown(self, wait_ms: int = SHUTDOWN_WAIT_MS) -> bool:
        """Cancel everything and wait for the workers; returns False when some did not stop in time."""
        self._shutting_down = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        for job in self._queue.unfinished():
            job.cancel_requested = True
            job.paused = False
            for record in job.items:
                if record.control is not None:
                    record.control.cancel()
            for record in job.cancel_waiting("Cancelled: the application is closing"):
                self.item_changed.emit(job.id, record.index)
            self._refresh(job)
        stopped = self._pool.waitForDone(wait_ms)
        if not stopped:
            log.warning("Some workers did not stop within %d ms", wait_ms)
        self._poll.stop()
        return stopped

    # ------------------------------------------------------------------ settings
    def _concurrency(self) -> int:
        return max(1, int(self._config.get("app", "max_concurrent_jobs", 2) or 1))

    def _released(self) -> bool:
        return bool(self._config.get("processing", "queue.auto_start", True)) or self._start_requested

    def _on_config(self, domain: str, keys: frozenset[str]) -> None:
        if domain in ("app", "processing"):
            with contextlib.suppress(RuntimeError):  # the Qt object is already gone
                self._wake.emit()  # safe from any thread; the pump runs in the GUI thread

    # ------------------------------------------------------------------ scheduling
    @Slot()
    def _pump(self) -> None:
        """Start as many waiting items as the concurrency limit allows."""
        if self._shutting_down:
            return
        limit = self._concurrency()
        if self._pool.maxThreadCount() != limit:
            self._pool.setMaxThreadCount(limit)
        if self._released():
            mode = str(self._config.get("processing", "queue.mode", "fifo"))
            priority = str(self._config.get("app", "priority", "normal"))
            while self._running < limit:
                picked = self._queue.next_item(mode)
                if picked is None:
                    break
                self._start(*picked, priority=priority)
        self._check_idle()

    def _start(self, job: Job, record: ItemRecord, *, priority: str) -> None:
        control = JobControl()
        job.set_state(record, ItemState.RUNNING)
        record.control = control
        record.attempts += 1
        record.started_at = time.time()
        record.finished_at = None
        record.error = None
        record.message = ""
        if job.started_at is None:
            job.started_at = record.started_at
        self._running += 1
        mailbox = _Mailbox()
        self._mailboxes[(job.id, record.index)] = mailbox
        self._log(job, f"{record.name}: started" + (f" (attempt {record.attempts})" if record.attempts > 1 else ""))
        self._pool.start(_ItemRunnable(
            self._signals, job.id, record.index, job.tool, record.work, job.options,
            self._services, control, mailbox, priority,
        ))
        if not self._poll.isActive():
            self._poll.start()
        self.item_changed.emit(job.id, record.index)
        self._refresh(job)

    @Slot(int, int, object)
    def _on_done(self, job_id: int, index: int, outcome: _Outcome) -> None:
        """A worker finished (GUI thread)."""
        mailbox = self._mailboxes.pop((job_id, index), None)
        self._running = max(0, self._running - 1)
        job = self._queue.get(job_id)
        if job is None:
            self._pump()
            return
        record = job.items[index]
        if mailbox is not None:
            self._deliver(job, record, mailbox)  # the last progress and log lines come first
        record.control = None
        record.finished_at = time.time()
        record.duration = outcome.duration

        if self._should_retry(job, record, outcome):
            error = outcome.error
            self._log(job, f"{record.name}: failed ({error.message if error else 'error'}); retrying ({record.attempts} of {job.retries + 1} tries used)")
            job.requeue(record)
            self.item_changed.emit(job_id, index)
        else:
            self._settle(job, record, outcome)
        self._refresh(job)
        if not self._mailboxes and not self._dirty:
            self._poll.stop()
        self._pump()

    def _should_retry(self, job: Job, record: ItemRecord, outcome: _Outcome) -> bool:
        return (
            outcome.state is ItemState.FAILED
            and outcome.retryable
            and not job.cancel_requested
            and not self._shutting_down
            and record.attempts <= job.retries
        )

    def _settle(self, job: Job, record: ItemRecord, outcome: _Outcome) -> None:
        """Record the final state of an item, write the history and apply the error policy."""
        job.set_state(record, outcome.state)
        record.result = outcome.result
        record.error = outcome.error
        if outcome.state in (ItemState.DONE, ItemState.SKIPPED):
            record.fraction = 1.0
        record.message = (outcome.result.message if outcome.result else "") or (outcome.error.message if outcome.error else "") or record.message
        self._log_outcome(job, record)
        if outcome.state is ItemState.FAILED and job.on_error == "stop" and not job.cancel_requested:
            dropped = job.cancel_waiting("Not started: stopped after an error")
            if dropped:
                self._log(job, f"Stopped after an error; {len(dropped):,} item(s) were not started")
                for other in dropped:
                    self.item_changed.emit(job.id, other.index)
        self._record_history(job, record)
        self.item_changed.emit(job.id, record.index)
        self.item_finished.emit(job.id, record.index)

    def _log_outcome(self, job: Job, record: ItemRecord) -> None:
        name = record.name
        state = record.state
        if state is ItemState.DONE:
            self._log(job, f"{name}: done in {human_duration(record.duration)}" + (f" \u2014 {record.message}" if record.message else ""))
        elif state is ItemState.SKIPPED:
            self._log(job, f"{name}: skipped" + (f" \u2014 {record.message}" if record.message else ""))
        elif state is ItemState.CANCELLED:
            self._log(job, f"{name}: cancelled")
        elif record.error is not None:
            error = record.error
            self._log(job, f"{name}: FAILED \u2014 {error.message}")
            if error.hint:
                self._log(job, f"    Hint: {error.hint}")
            for line in error.detail.splitlines()[-20:]:
                self._log(job, f"    {line}")
            log.warning("%s failed: %s", name, error.message)

    def _record_history(self, job: Job, record: ItemRecord) -> None:
        if self._history is None:
            return
        try:
            self._history.record(job, record)
        except Exception:  # the history is a convenience; it must never break the queue
            log.warning("Could not write the history entry for %s", record.name, exc_info=True)

    # ------------------------------------------------------------------ progress polling
    def _poll_mailboxes(self) -> None:
        touched: set[int] = set()
        for (job_id, index), mailbox in list(self._mailboxes.items()):
            job = self._queue.get(job_id)
            if job is not None and self._deliver(job, job.items[index], mailbox):
                self.item_changed.emit(job_id, index)
                touched.add(job_id)
        changed = touched | self._dirty
        self._dirty.clear()
        for job_id in changed:
            self.job_changed.emit(job_id)
        if not self._mailboxes:
            self._poll.stop()

    def _deliver(self, job: Job, record: ItemRecord, mailbox: _Mailbox) -> bool:
        """Move a worker's latest progress and log lines into the job; True when the progress changed."""
        progress, lines = mailbox.take()
        for line in lines:
            self._log(job, f"{record.name}: {line}")
        if progress is None or record.state is not ItemState.RUNNING:
            return False
        fraction, message = progress
        job.set_fraction(record, fraction)
        record.message = message
        return True

    # ------------------------------------------------------------------ bookkeeping
    def _refresh(self, job: Job) -> None:
        """Recompute the job state from its items and announce what changed."""
        previous = job.state
        counts = job.counts
        if counts[ItemState.QUEUED] + counts[ItemState.RUNNING] == 0:
            if job.cancel_requested and counts[ItemState.CANCELLED]:
                state = JobState.CANCELLED
            else:
                state = JobState.FAILED if counts[ItemState.FAILED] else JobState.DONE
        elif job.paused:
            state = JobState.PAUSED
        elif job.started_at is not None:
            state = JobState.RUNNING
        else:
            state = JobState.QUEUED
        job.state = state
        just_finished = state.finished and not previous.finished
        if just_finished:
            job.finished_at = time.time()
            self._log(job, f"Finished: {job.summary()} in {human_duration(job.duration)}")
            log.info("Job %d finished: %s", job.id, job.summary())
        if state is not previous:
            self._dirty.discard(job.id)
            self.job_changed.emit(job.id)
        else:
            self._dirty.add(job.id)  # counters only: the next poll tick announces it
            if not self._poll.isActive():
                self._poll.start()
        if just_finished:
            self.job_finished.emit(job.id)
            for removed in self._queue.prune(MAX_FINISHED_JOBS):
                self.job_removed.emit(removed)
        self._emit_activity()

    def _emit_activity(self) -> None:
        count = len(self._queue.unfinished())
        if count != self._activity:
            self._activity = count
            self.activity_changed.emit(count)
        if count:
            self._was_active = True

    def _check_idle(self) -> None:
        if self._queue.unfinished():
            return
        self._start_requested = False  # held jobs need a new "Start queue" next time
        if self._was_active:
            self._was_active = False
            self.queue_idle.emit()

    def _log(self, job: Job, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')}  {text}"
        job.log.append(line)
        self.log_added.emit(job.id, line)
