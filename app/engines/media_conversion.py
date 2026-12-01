"""Shared FFmpeg output handling for audio and video converters."""

from __future__ import annotations

import contextlib
import math
import os
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from app.core.control import JobControl
from app.core.errors import ToolError
from app.core.naming import OutputTarget
from app.engines.ffmpeg_engine import FFmpegConfig


def convert_to_target(
    config: FFmpegConfig,
    target: OutputTarget,
    command_for_output: Callable[[Path], list[str]],
    *,
    duration: float,
    control: JobControl,
    progress: Callable[[float, str], None],
    log: Callable[[str], None],
) -> Path:
    """Transcode to a sibling temporary file and atomically publish a complete result."""
    if target.skip:
        return target.path
    temporary = _create_temporary_output(target.path)
    last_fraction = 0.0

    def report(line: str) -> None:
        nonlocal last_fraction
        key, separator, value = line.partition("=")
        if not separator:
            return
        if key == "progress" and value == "end":
            last_fraction = 1.0
            progress(1.0, "Finished")
        elif key in {"out_time_us", "out_time_ms"} and duration > 0:
            try:
                seconds = int(value) / 1_000_000
            except ValueError:
                return
            fraction = min(0.99, max(last_fraction, seconds / duration))
            if fraction > last_fraction:
                last_fraction = fraction
                progress(fraction, "Encoding")

    try:
        argv = command_for_output(temporary)
        if not argv or os.path.abspath(argv[-1]) != os.path.abspath(temporary):
            raise ValueError("the FFmpeg output path must be the final argument")
        argv[-1:-1] = ["-progress", "pipe:1", "-nostats"]
        config.run(
            argv,
            control=control,
            on_stdout_line=report,
            on_stderr_line=lambda line: log(line) if line.strip() else None,
        )
        control.check()
        if not temporary.is_file() or temporary.stat().st_size == 0:
            raise ToolError("FFmpeg did not create an output file", detail=temporary.name)
        try:
            os.replace(temporary, target.path)
        except OSError as exc:
            raise ToolError(
                f"Could not publish {target.path.name}: {exc.strerror or exc}",
                hint="Check that the output folder is writable and has enough free space.",
            ) from exc
        return target.path
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()


def _create_temporary_output(target: Path) -> Path:
    """Create a unique sibling whose extension still identifies the output container."""
    for _attempt in range(10):
        candidate = target.parent / f".{target.stem}.{uuid4().hex}.partial{target.suffix}"
        try:
            descriptor = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ToolError(
                f"Could not prepare an output file in {target.parent}: {exc.strerror or exc}",
                hint="Choose a writable output folder and check available disk space.",
            ) from exc
        os.close(descriptor)
        return candidate
    raise ToolError("Could not reserve a temporary output name", hint="Try another output folder.")


def progress_duration(duration: float, start: float, end: float) -> float:
    """Return the known length of the requested segment, or zero when it is unknown."""
    if not math.isfinite(duration) or duration <= 0:
        return 0.0
    stop = end if end > 0 else duration
    return max(0.0, min(duration, stop) - min(duration, start))


def parse_seconds(value: object, label: str) -> float:
    """Coerce a non-negative finite duration option."""
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{label} must be a number of seconds") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ToolError(f"{label} must be a non-negative finite number of seconds")
    return seconds


def stream_index(streams: tuple[object, ...], index: int, kind: str) -> int:
    """Validate a zero-based ordinal into a probed stream collection."""
    if index < 0 or index >= len(streams):
        raise ToolError(f"No {kind} stream {index + 1} exists in this file")
    return index


def seconds_arg(seconds: float) -> str:
    """Format a positive FFmpeg time value without unnecessary precision."""
    return f"{seconds:.6f}".rstrip("0").rstrip(".") or "0"
