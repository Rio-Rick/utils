"""Builders for the history tests: jobs and finished items without running anything."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.jobs import ErrorInfo, ItemRecord, ItemState, Job
from app.tools.base import BatchTool, Category, ItemResult, RunContext, WorkItem

if TYPE_CHECKING:
    from app.core.history_manager import HistoryEntry, HistoryManager


class HistoryTool(BatchTool):
    """A tool with one ordinary and one sensitive option. Never run by these tests."""

    id = "test.history"
    name = "History tool"
    description = "Test double"
    category = Category.OTHER
    config_domain = "historytest"
    options = (
        Setting("quality", Kind.INT, 80, "Quality", minimum=1, maximum=100),
        Setting("secret", Kind.STR, "", "Secret", sensitive=True),
    )

    def check_options(self, options: Mapping[str, Any]) -> None:
        if options["quality"] == 13:
            raise ToolError("Unlucky quality")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        return ItemResult()


class OtherTool(HistoryTool):
    id = "test.other"
    name = "Other tool"
    config_domain = "othertest"


def touch(path: Path, size: int = 10) -> Path:
    """Create a file of ``size`` bytes (and its folder)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def make_record(
    source: Path | None,
    state: ItemState = ItemState.DONE,
    *,
    index: int = 1,
    outputs: Sequence[Path] = (),
    meta: Mapping[str, Any] | None = None,
    message: str = "",
    error: ErrorInfo | None = None,
    duration: float = 1.5,
    finished_at: float = 1_700_000_000.0,
    work: WorkItem | None = None,
) -> ItemRecord:
    """A finished item the way the job manager leaves it."""
    work = work or WorkItem(source, source.parent if source else None, extra={"index": index})
    has_result = state in (ItemState.DONE, ItemState.SKIPPED)
    result = ItemResult(outputs=list(outputs), message=message, skipped=state is ItemState.SKIPPED, meta=dict(meta or {})) if has_result else None
    return ItemRecord(
        index=index,
        work=work,
        state=state,
        message=message,
        result=result,
        error=error,
        attempts=1,
        finished_at=finished_at,
        duration=duration,
    )


def make_job(
    records: Sequence[ItemRecord],
    *,
    job_id: int = 1,
    tool: BatchTool | None = None,
    options: Mapping[str, Any] | None = None,
    preset: str = "",
) -> Job:
    return Job(id=job_id, tool=tool or HistoryTool(), options=dict(options or {}), items=list(records), preset=preset)


def add(
    history: HistoryManager,
    source: Path | str,
    state: ItemState = ItemState.DONE,
    *,
    tool: BatchTool | None = None,
    job_id: int = 1,
    preset: str = "",
    options: Mapping[str, Any] | None = None,
    **fields: Any,
) -> int:
    """Record one item and return the id of its entry."""
    record = make_record(Path(source), state, **fields)
    entry_id = history.record(make_job([record], tool=tool, job_id=job_id, preset=preset, options=options), record)
    assert entry_id is not None
    return entry_id


def entry_of(history: HistoryManager, entry_id: int) -> HistoryEntry:
    entry = history.get(entry_id)
    assert entry is not None
    return entry
