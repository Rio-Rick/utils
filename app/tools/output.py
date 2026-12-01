"""Shared atomic writers for tool result files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.core.errors import ToolError
from app.core.fsutil import part_file
from app.core.naming import OutputTarget
from app.tools.base import RunContext


def write_json_target(target: OutputTarget, value: Any, ctx: RunContext) -> Path:
    """Write a structured report with stable, human-readable JSON."""
    if target.skip:
        return target.path
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with part_file(target.path) as temporary:
            temporary.write_text(text, encoding="utf-8")
            ctx.control.check()
    except (OSError, TypeError, ValueError) as exc:
        raise ToolError(f"Could not write {target.path.name}: {exc}") from exc
    return target.path
