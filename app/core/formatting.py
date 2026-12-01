"""Display helpers shared by tools, history and the UI (no Qt, no I/O)."""

from __future__ import annotations

import math
import re

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def human_size(num_bytes: float) -> str:
    """``1536`` -> ``"1.5 KB"`` (1024 based, like the ``target size`` options)."""
    if not math.isfinite(num_bytes):
        return "-"
    size = abs(float(num_bytes))
    unit = _UNITS[0]
    for unit in _UNITS:
        if round(size, 1) < 1024 or unit == _UNITS[-1]:
            break
        size /= 1024
    text = f"{size:.0f}" if unit == "B" else f"{size:.1f}"
    return f"{'-' if num_bytes < 0 else ''}{text} {unit}"


def human_duration(seconds: float) -> str:
    """``0.42`` -> ``"420 ms"``, ``75`` -> ``"1 min 15 s"``, ``3725`` -> ``"1 h 02 min"``."""
    if not math.isfinite(seconds) or seconds < 0:
        return "-"
    if seconds < 1:
        return f"{round(seconds * 1000)} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    whole = int(round(seconds))
    minutes, secs = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes} min {secs:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def timecode(seconds: float, *, fraction: bool = False) -> str:
    """``3725.5`` -> ``"01:02:05"`` (``"01:02:05.500"`` with ``fraction``)."""
    seconds = max(0.0, seconds if math.isfinite(seconds) else 0.0)
    total_ms = int(round(seconds * 1000)) if fraction else int(seconds) * 1000
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    base = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{base}.{millis:03d}" if fraction else base


_NUMBER = re.compile(r"\d+(?:\.\d+)?|\.\d+")
_UNITS_FORM = re.compile(r"(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+(?:\.\d+)?|\.\d+)s)?")
MAX_TIMECODE_SECONDS = 10 * 365 * 86400


def parse_timecode(text: str) -> float:
    """Parse ``"90"``, ``"90.5"``, ``"1:30"``, ``"01:02:03.25"`` or ``"1h2m3s"`` into seconds.

    Raises :class:`ValueError` for anything else (negative numbers, ``"1:75"``, empty text).
    """
    raw = "".join(str(text).lower().split())
    if not raw:
        raise ValueError("empty time")
    if ":" in raw:
        parts = raw.split(":")
        *head, last = parts
        if len(parts) > 3 or any(not p.isdigit() for p in head) or not _NUMBER.fullmatch(last):
            raise ValueError(f"invalid time {text!r}")
        if float(last) >= 60 or (len(parts) == 3 and int(head[1]) >= 60):
            raise ValueError(f"invalid time {text!r}: minutes and seconds must be below 60")
        seconds = float(last)
        for value, factor in zip(reversed(head), (60, 3600), strict=False):
            seconds += int(value) * factor
    elif _NUMBER.fullmatch(raw):
        seconds = float(raw)
    else:
        match = _UNITS_FORM.fullmatch(raw)
        if match is None or not any(match.groupdict().values()):
            raise ValueError(f"invalid time {text!r}")
        seconds = int(match["h"] or 0) * 3600 + int(match["m"] or 0) * 60 + float(match["s"] or 0)
    if not math.isfinite(seconds) or seconds > MAX_TIMECODE_SECONDS:
        raise ValueError(f"time {text!r} is out of range")
    return seconds


def human_bitrate(bits_per_second: float) -> str:
    """``4_500_000`` -> ``"4.5 Mb/s"``, ``128_000`` -> ``"128 kb/s"`` (decimal units, like FFmpeg)."""
    if not math.isfinite(bits_per_second) or bits_per_second <= 0:
        return "-"
    # The thresholds sit half a unit early so that rounding never yields "1000 kb/s".
    if bits_per_second < 999.5:
        return f"{bits_per_second:.0f} b/s"
    if bits_per_second < 999_500:
        return f"{bits_per_second / 1000:.0f} kb/s"
    return f"{bits_per_second / 1_000_000:.1f} Mb/s"


def reduction_text(before: float, after: float) -> str:
    """Size change as text: ``"-72%"`` (smaller), ``"+12%"`` (bigger), ``"0%"``."""
    if before <= 0:
        return "-"
    change = (after / before - 1) * 100
    if abs(change) < 0.5:
        return "0%"
    return f"{change:+.0f}%".replace("-", "\u2212")
