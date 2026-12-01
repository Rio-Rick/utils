"""Choosing the moments of a video to extract (planning) and reading single frames (frame sources).

Planning is pure arithmetic (:func:`plan_frames`) so it can be tested and previewed without a
video. Frame sources hide the backend: one short FFmpeg process per frame (seek, decode one
picture, pipe it back), or OpenCV when FFmpeg is not installed.

Times are seconds from the start of the video. Frame numbers start at 0 and are approximate for
variable frame rate videos.
"""

from __future__ import annotations

import io
import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from PIL import Image

from app.core.control import JobControl
from app.core.errors import DependencyMissing, ProcessError, ToolError
from app.core.formatting import parse_timecode, timecode
from app.engines.ffmpeg_engine import FFmpegConfig, MediaInfo, StreamInfo, friendly_error, missing_ffmpeg
from app.engines.process import path_arg

log = logging.getLogger(__name__)

_T = TypeVar("_T")

EXTRACT_MODES = ("count", "seconds", "frames", "timestamps", "keyframes", "auto")
FRAME_TIMEOUT = 120.0  # one frame never needs longer, even from a long GOP of a huge video
_EPS = 1e-6
_NICE_INTERVALS = (
    0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300, 450, 600, 900,
    1200, 1800, 2700, 3600, 5400, 7200, 10800, 14400, 21600, 43200, 86400,
)  # fmt: skip


# --------------------------------------------------------------------------- planning
@dataclass(frozen=True, slots=True)
class ExtractionSpec:
    """How to choose frames.

    ``mode`` is one of :data:`EXTRACT_MODES`:

    * ``count`` - ``count`` frames at the centres of equal parts of the range
    * ``seconds`` - one frame every ``interval_seconds``
    * ``frames`` - one frame every ``interval_frames`` frames
    * ``timestamps`` - the times in ``timestamps`` (``"0:30, 1:15"`` or a list)
    * ``keyframes`` - the video's keyframes (thinned out to ``max_frames``)
    * ``auto`` - a round interval (5 s, 30 s, 5 min ...) that gives about ``auto_target`` frames

    ``start``/``end`` limit the range (``end`` 0 = to the end of the video).
    """

    mode: str = "count"
    interval_seconds: float = 10.0
    interval_frames: int = 250
    count: int = 25
    timestamps: str | Sequence[float | str] = ""
    start: float = 0.0
    end: float = 0.0
    max_frames: int = 400
    auto_target: int = 25


@dataclass(frozen=True, slots=True)
class PlannedFrame:
    """One frame to extract: where (``time``) and which frame that is (``number``, -1 when unknown)."""

    time: float
    number: int = -1


@dataclass(frozen=True, slots=True)
class FramePlan:
    """The result of :func:`plan_frames`."""

    frames: tuple[PlannedFrame, ...]
    notes: tuple[str, ...] = ()
    interval: float = 0.0  # spacing in seconds when the frames are evenly spread, else 0
    start: float = 0.0
    end: float = 0.0

    def __len__(self) -> int:
        return len(self.frames)

    @property
    def times(self) -> list[float]:
        return [frame.time for frame in self.frames]


@dataclass(frozen=True, slots=True)
class VideoPreview:
    """What a video page shows next to the settings: the file's facts and a few of the frames it would extract."""

    info: MediaInfo
    frames: tuple[tuple[float, Image.Image], ...] = ()
    total: int = 0  # how many frames the current settings extract in all
    notes: tuple[str, ...] = ()  # planning remarks, or why there is nothing to show


def parse_timestamps(value: str | Sequence[float | str]) -> list[float]:
    """``"0:30, 1:15 2m"`` or ``[30, "1:15"]`` -> seconds. Raises :class:`ToolError` naming the bad entries."""
    items: list[float | str]
    if isinstance(value, str):
        items = [token for token in re.split(r"[,;\s]+", value.strip()) if token]
    else:
        items = list(value)
    seconds: list[float] = []
    bad: list[str] = []
    for item in items:
        try:
            if isinstance(item, str):
                seconds.append(parse_timecode(item))
            elif math.isfinite(item) and item >= 0:
                seconds.append(float(item))
            else:
                bad.append(str(item))
        except ValueError:
            bad.append(str(item))
    if bad:
        shown = ", ".join(bad[:5]) + (" ..." if len(bad) > 5 else "")
        raise ToolError(f"Invalid timestamp: {shown}", hint="Use seconds (90.5), minutes:seconds (1:30) or hours:minutes:seconds (1:02:03).")
    return seconds


def nice_interval(ideal: float) -> float:
    """The smallest round interval (0.5 s, 5 s, 30 s, 5 min, 1 h ...) that is at least ``ideal`` seconds."""
    for value in _NICE_INTERVALS:
        if value >= ideal - _EPS:
            return float(value)
    return float(math.ceil(ideal / 86400) * 86400)


def validate_spec(spec: ExtractionSpec) -> None:
    """Raise :class:`ToolError` for a specification that is wrong whatever the video is (checked again by :func:`plan_frames`)."""
    if spec.mode not in EXTRACT_MODES:
        raise ToolError(f"Unknown extraction mode '{spec.mode}'", hint="Choose one of: " + ", ".join(EXTRACT_MODES) + ".")
    if spec.max_frames < 1:
        raise ToolError("The frame limit must be at least 1")
    for name, value in (("start", spec.start), ("end", spec.end)):
        if not math.isfinite(value) or value < 0:
            raise ToolError(f"The {name} time must be zero or more")
    if spec.end > 0 and spec.end <= spec.start:
        raise ToolError("The end time must be after the start time")
    if spec.mode == "seconds" and not (math.isfinite(spec.interval_seconds) and spec.interval_seconds > 0):
        raise ToolError("The interval must be greater than 0 seconds")
    if spec.mode == "frames" and spec.interval_frames < 1:
        raise ToolError("The frame interval must be at least 1 frame")
    if spec.mode == "count" and spec.count < 1:
        raise ToolError("The number of images must be at least 1")
    if spec.mode == "timestamps" and not parse_timestamps(spec.timestamps):
        raise ToolError("No timestamps were given", hint="Enter times such as 0:30, 1:15, 2:00 (separated by commas or spaces).")


def _resolve_range(duration: float, spec: ExtractionSpec, notes: list[str]) -> tuple[float, float]:
    start = spec.start
    if duration <= 0:
        if spec.mode != "timestamps":
            raise ToolError("The length of this video is unknown", hint="Choose 'Specific timestamps' and enter the times to extract.")
        return start, spec.end if spec.end > 0 else math.inf
    if start >= duration - _EPS:
        raise ToolError(f"The start time ({timecode(start)}) is not before the end of the video ({timecode(duration)})")
    end = spec.end if spec.end > 0 else duration
    if end > duration:
        notes.append("The end time is after the end of the video; the video's real end is used.")
        end = duration
    if end <= start + _EPS:
        raise ToolError("The end time must be after the start time")
    return start, end


def _check_limit(count: int, limit: int) -> None:
    if count > limit:
        raise ToolError(
            f"That would extract {count:,} frames, more than the limit of {limit:,}",
            hint="Use a longer interval or fewer images, or raise the frame limit in the tool's advanced settings.",
        )


def _evenly(start: float, end: float, step: float, limit: int) -> list[float]:
    """``start, start + step, ...`` while before ``end`` (the count is checked before anything is built)."""
    count = int((end - start - _EPS) // step) + 1
    _check_limit(count, limit)
    return [start + k * step for k in range(count)]


def thin(items: Sequence[_T], keep: int) -> list[_T]:
    """``keep`` items spread evenly over ``items`` (first and last included)."""
    if keep >= len(items):
        return list(items)
    if keep == 1:
        return [items[len(items) // 2]]
    return [items[round(i * (len(items) - 1) / (keep - 1))] for i in range(keep)]


def _timestamp_times(spec: ExtractionSpec, duration: float, fps: float, start: float, end: float, notes: list[str]) -> list[float]:
    requested = parse_timestamps(spec.timestamps)
    period = 1 / fps if fps > 0 else 0.04
    last_frame = max(0.0, duration - period) if duration > 0 else math.inf
    kept: list[float] = []
    outside = 0
    for value in sorted({round(t, 3) for t in requested}):
        # A request for the very end (or half a frame beyond it) means "the last frame".
        if value < start - _EPS or value > end + period / 2:
            outside += 1
        else:
            kept.append(min(value, last_frame))
    if outside:
        notes.append(f"{outside} timestamp{'s were' if outside != 1 else ' was'} outside the selected range and skipped.")
    if not kept:
        raise ToolError("None of the timestamps are inside the selected part of the video", hint=f"The video is {timecode(duration)} long." if duration > 0 else "")
    return sorted(set(kept))


def plan_frames(duration: float, fps: float, spec: ExtractionSpec, keyframes: Sequence[float] | None = None) -> FramePlan:
    """Decide which frames to extract.

    ``duration`` (seconds) and ``fps`` come from the probe (``fps`` 0 = unknown). ``keyframes`` are
    needed for the ``keyframes`` mode. Raises :class:`ToolError` for impossible requests (empty
    range, too many frames, unknown frame rate ...).
    """
    validate_spec(spec)
    notes: list[str] = []
    start, end = _resolve_range(duration, spec, notes)
    span = end - start
    interval = 0.0
    times: list[float]
    mode = spec.mode
    if mode == "seconds":
        interval = spec.interval_seconds
        times = _evenly(start, end, interval, spec.max_frames)
    elif mode == "frames":
        if fps <= 0:
            raise ToolError("The frame rate of this video is unknown", hint="Choose 'Every X seconds' instead.")
        interval = spec.interval_frames / fps
        times = _evenly(start, end, interval, spec.max_frames)
    elif mode == "auto":
        interval = nice_interval(span / max(1, spec.auto_target))
        times = _evenly(start, end, interval, spec.max_frames)
    elif mode == "count":
        _check_limit(spec.count, spec.max_frames)
        interval = span / spec.count
        times = [start + (i + 0.5) * interval for i in range(spec.count)]
    elif mode == "timestamps":
        times = _timestamp_times(spec, duration, fps, start, end, notes)
    else:  # keyframes
        if keyframes is None:
            raise ToolError("Keyframe positions are not available", hint="Keyframes are read with FFprobe (part of FFmpeg).")
        found = sorted(t for t in keyframes if start - _EPS <= t < end - _EPS)
        if not found:
            raise ToolError("No keyframes were found in the selected range", hint="Choose another extraction mode.")
        if len(found) > spec.max_frames:
            notes.append(f"The video has {len(found):,} keyframes here; {spec.max_frames:,} evenly spread ones are used.")
        times = thin(found, spec.max_frames)
    _check_limit(len(times), spec.max_frames)
    frames = tuple(PlannedFrame(t, math.ceil(t * fps - 1e-4) if fps > 0 else -1) for t in times)
    return FramePlan(frames, tuple(notes), interval, start, end if math.isfinite(end) else duration)


# --------------------------------------------------------------------------- frame sources
class FrameSource(Protocol):
    """Reads single frames of one video; ``frame_at`` returns an RGB image or ``None`` when there is none."""

    backend: str
    last_error: ToolError | None
    display_size: tuple[int, int]  # the video as the viewer sees it (rotation and pixel aspect ratio applied)

    def frame_at(self, seconds: float, size: tuple[int, int] | None = None) -> Image.Image | None:
        """The first frame at or after ``seconds``, scaled to exactly ``size`` (display size when omitted)."""
        ...

    def close(self) -> None: ...


class FFmpegFrameSource:
    """Frames via FFmpeg: ``-ss`` (accurate seek), one decoded picture, raw PPM through a pipe.

    Scaling, rotation (display matrix) and pixel aspect ratio are handled by FFmpeg, so a frame
    already has the final size. ``fast_seek`` trades exact positions for speed (it returns the
    keyframe before the requested time).
    """

    backend = "ffmpeg"

    def __init__(self, cfg: FFmpegConfig, path: Path | str, info: MediaInfo, *, control: JobControl | None = None, fast_seek: bool = False) -> None:
        cfg.require_ffmpeg()
        video = info.video
        if video is None:
            raise ToolError(f"{Path(path).name} has no video", hint="Choose a file that contains a video stream.")
        self.cfg = cfg
        self.path = Path(path)
        self.control = control
        self.fast_seek = fast_seek
        self.last_error: ToolError | None = None
        self._stream: StreamInfo = video
        self.display_size: tuple[int, int] = video.display_size

    def _needs_scaling(self, size: tuple[int, int]) -> bool:
        stream = self._stream
        decoded = (stream.height, stream.width) if stream.rotation % 180 == 90 else (stream.width, stream.height)
        return size != decoded or abs(stream.sar - 1.0) > 0.01

    def _argv(self, seconds: float, size: tuple[int, int]) -> list[str]:
        argv = [*self.cfg.command(), *self.cfg.decode_args()]
        if self.fast_seek:
            # Without -copyts the constant-frame-rate sync drops every frame before the target, which
            # undoes -noaccurate_seek and decodes the whole stretch up to it anyway.
            argv += ["-noaccurate_seek", "-copyts"]
        argv += ["-ss", f"{max(0.0, seconds):.3f}", "-i", path_arg(self.path), "-map", f"0:{self._stream.index}", "-frames:v", "1"]
        if self._needs_scaling(size):
            argv += ["-vf", f"scale={size[0]}:{size[1]}:flags=lanczos,setsar=1"]
        return [*argv, "-f", "image2pipe", "-c:v", "ppm", "pipe:1"]

    @staticmethod
    def _attempts(seconds: float) -> list[float]:
        """The requested time, then slightly earlier ones: a time past the last frame yields nothing."""
        tries = [max(0.0, seconds)]
        for back in (0.5, 2.0):
            if seconds - back >= 0 and seconds - back not in tries:
                tries.append(seconds - back)
        return tries

    @staticmethod
    def _decode(data: bytes) -> Image.Image | None:
        if not data:
            return None
        try:
            image = Image.open(io.BytesIO(data))
            image.load()
        except (OSError, ValueError, Image.DecompressionBombError):
            log.debug("FFmpeg returned a picture that could not be decoded")
            return None
        return image if image.mode == "RGB" else image.convert("RGB")

    def frame_at(self, seconds: float, size: tuple[int, int] | None = None) -> Image.Image | None:
        target = (max(1, size[0]), max(1, size[1])) if size else self.display_size
        stored = self._stream.width * self._stream.height
        limit = 4096 + 6 * max(stored, target[0] * target[1])  # a PPM is 3 bytes per pixel; allow twice that
        for attempt in self._attempts(seconds):
            try:
                result = self.cfg.run(
                    self._argv(attempt, target),
                    control=self.control,
                    timeout=self.cfg.timeout or FRAME_TIMEOUT,
                    capture_stdout=True,
                    stdout_limit=limit,
                )
            except ProcessError as exc:
                self.last_error = friendly_error(exc, self.path.name)
                log.debug("no frame at %.3f s: %s", attempt, exc.message)
                return None
            image = self._decode(result.stdout)
            if image is not None:
                return image
        return None

    def close(self) -> None:
        """Nothing is kept open between frames."""


class OpenCVFrameSource:
    """Frames via OpenCV, for machines without FFmpeg (no keyframe list, fewer formats)."""

    backend = "opencv"

    def __init__(self, path: Path | str, *, control: JobControl | None = None) -> None:
        try:
            import cv2  # type: ignore[import-not-found]
        except ImportError as exc:
            raise missing_ffmpeg() from exc
        self._cv2 = cv2
        self.path = Path(path)
        self.control = control
        self.last_error: ToolError | None = None
        self._capture = cv2.VideoCapture(path_arg(self.path))
        if not self._capture.isOpened():
            self._capture.release()
            raise ToolError(f"{self.path.name} could not be opened", hint="The file is not a video OpenCV can read; install FFmpeg for wider format support.")
        width = int(self._capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(self._capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        self.display_size: tuple[int, int] = (width, height)

    def frame_at(self, seconds: float, size: tuple[int, int] | None = None) -> Image.Image | None:
        if self.control is not None:
            self.control.check()
        cv2 = self._cv2
        self._capture.set(cv2.CAP_PROP_POS_MSEC, max(0.0, seconds) * 1000.0)
        ok, frame = self._capture.read()
        if not ok or frame is None:
            return None
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        if size and image.size != tuple(size):
            image = image.resize((max(1, size[0]), max(1, size[1])), Image.Resampling.LANCZOS)
        return image

    def close(self) -> None:
        self._capture.release()


def open_frame_source(
    path: Path | str, cfg: FFmpegConfig, info: MediaInfo, *, control: JobControl | None = None, fast_seek: bool = False
) -> FrameSource:
    """FFmpeg when it is installed, else OpenCV, else :class:`DependencyMissing` with install instructions."""
    if cfg.ffmpeg:
        return FFmpegFrameSource(cfg, path, info, control=control, fast_seek=fast_seek)
    try:
        return OpenCVFrameSource(path, control=control)
    except DependencyMissing as exc:
        raise missing_ffmpeg(cfg.install_hint) from exc
