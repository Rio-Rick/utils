"""Run history entries again ("Retry" on the History page).

Kept apart from the job manager so it stays Qt-free: anything with a ``submit`` method works,
which also makes it easy to test.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.core.errors import ToolError
from app.tools.base import BatchTool

if TYPE_CHECKING:
    from app.core.history_manager import HistoryEntry
    from app.core.jobs import Job
    from app.core.services import Services
    from app.tools.base import WorkItem


class Submitter(Protocol):
    """What :func:`resubmit` needs from the job manager."""

    def submit(
        self, tool: BatchTool, items: Sequence[WorkItem], options: Mapping[str, Any], *, title: str = "", preset: str = ""
    ) -> Job: ...


@dataclass(slots=True)
class ResubmitResult:
    """What happened to the entries passed to :func:`resubmit`."""

    jobs: list[Job] = field(default_factory=list)
    missing: list[HistoryEntry] = field(default_factory=list)  # an input file no longer exists
    unavailable: list[tuple[HistoryEntry, str]] = field(default_factory=list)  # entry and the reason it cannot run

    @property
    def queued(self) -> int:
        """Number of work items that were queued."""
        return sum(job.total for job in self.jobs)

    @property
    def skipped(self) -> int:
        """Number of entries that were not queued."""
        return len(self.missing) + len(self.unavailable)


def resubmit(entries: Sequence[HistoryEntry], services: Services, manager: Submitter) -> ResubmitResult:
    """Queue ``entries`` again, one job per tool, option set and preset.

    The options stored with an entry are applied on top of the current settings (values that were
    never stored, such as secrets, come from the current settings). Entries whose input files are
    gone, or that cannot run any more (tool removed or turned off, missing dependency, stored
    options no longer valid, batch limit reached), are listed in the result instead of being queued.
    The same input is queued only once, even when several entries name it.
    """
    result = ResubmitResult()
    groups: dict[tuple[str, str, str], list[HistoryEntry]] = {}
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for entry in entries:
        options_key = "" if entry.options is None else json.dumps(entry.options, sort_keys=True, default=str)
        identity = (entry.tool_id, options_key, entry.inputs)
        if identity in seen:
            continue
        seen.add(identity)
        if not all(os.path.exists(path) for path in entry.inputs):
            result.missing.append(entry)
            continue
        groups.setdefault((entry.tool_id, options_key, entry.preset), []).append(entry)

    disabled = services.plugins.disabled_ids()
    for (tool_id, _options_key, preset), group in groups.items():
        tool = services.plugins.get(tool_id)
        if not isinstance(tool, BatchTool):
            result.unavailable.extend((entry, "This tool is no longer available") for entry in group)
            continue
        reason = _blocked_reason(tool, services, disabled)
        if not reason:
            try:
                options = tool.resolve_options(services, overrides=group[0].options)
                job = manager.submit(tool, [entry.work_item() for entry in group], options, title=f"Retry: {tool.name}", preset=preset)
            except ToolError as exc:
                reason = exc.message + (f" ({exc.detail.splitlines()[0]})" if exc.detail else "")
            else:
                result.jobs.append(job)
        if reason:
            result.unavailable.extend((entry, reason) for entry in group)
    return result


def _blocked_reason(tool: BatchTool, services: Services, disabled: set[str]) -> str:
    """Why ``tool`` cannot run right now; empty when it can."""
    if tool.id in disabled:
        return "This tool is turned off in the plugin settings"
    availability = services.plugins.availability(tool)
    return "" if availability.ok else availability.message
