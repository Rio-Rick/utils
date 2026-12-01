"""FFmpeg / FFprobe engine: finding the programs, reading media information, listing keyframes.

Everything that talks to ``ffmpeg``/``ffprobe`` lives here or in :mod:`app.engines.frames`
(frame extraction), so the tools only describe *what* they want. Programs are always
started through :func:`app.engines.process.run_process` with argument lists.

Reading media information prefers ``ffprobe`` (JSON). Without it the text FFmpeg prints
for ``ffmpeg -i`` is parsed, and without FFmpeg OpenCV (optional) supplies the basics.
"""

from __future__ import annotations

import json
import logging
import math
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.control import JobControl
from app.core.errors import DependencyMissing, ProcessError, ToolError
from app.core.formatting import human_bitrate, human_size, timecode
from app.engines.process import DEFAULT_STDOUT_LIMIT, ProcessResult, path_arg, run_process

if TYPE_CHECKING:
    from app.core.services import Services

log = logging.getLogger(__name__)

PROBE_TIMEOUT = 60.0
KEYFRAME_TIMEOUT = 600.0
VIDEO_EXTENSIONS = frozenset(
    {"mp4", "m4v", "mkv", "webm", "avi", "mov", "wmv", "flv", "mpg", "mpeg", "ts", "mts", "m2ts", "3gp", "ogv", "vob", "divx", "asf", "f4v"}
)
AUDIO_EXTENSIONS = frozenset({"mp3", "wav", "flac", "aac", "ogg", "oga", "opus", "m4a", "wma", "aiff", "aif", "mka", "ac3", "amr"})


# --------------------------------------------------------------------------- configuration
@dataclass(frozen=True, slots=True)
class FFmpegConfig:
    """Where the programs are and the user's extra arguments (``advanced.ffmpeg.*``, ``processing.threads``)."""

    ffmpeg: str | None = None
    ffprobe: str | None = None
    env: Mapping[str, str] | None = None
    global_args: tuple[str, ...] = ()
    input_args: tuple[str, ...] = ()
    output_args: tuple[str, ...] = ()
    loglevel: str = "error"
    threads: int = 0
    priority: str = "normal"
    timeout: float | None = None
    install_hint: str = ""

    @classmethod
    def from_services(cls, services: Services) -> FFmpegConfig:
        """Resolve the executables and all related settings from the shared services."""
        config, deps = services.config, services.deps

        def args(key: str) -> tuple[str, ...]:
            return tuple(shlex.split(str(config.get("advanced", key, "") or "")))

        ffmpeg = deps.path("ffmpeg")
        timeout = int(config.get("advanced", "limits.process_timeout", 0) or 0)
        return cls(
            ffmpeg=ffmpeg,
            ffprobe=deps.path("ffprobe"),
            env=deps.environment() or None,
            global_args=args("ffmpeg.global_args"),
            input_args=args("ffmpeg.input_args"),
            output_args=args("ffmpeg.output_args"),
            loglevel=str(config.get("advanced", "ffmpeg.loglevel", "error")),
            threads=int(config.get("processing", "threads", 0) or 0),
            priority=str(config.get("app", "priority", "normal")),
            timeout=float(timeout) if timeout > 0 else None,
            install_hint="" if ffmpeg else deps.install_command_for(["ffmpeg"]),
        )

    def require_ffmpeg(self) -> str:
        """Path of ``ffmpeg`` or :class:`DependencyMissing` with an install hint."""
        if not self.ffmpeg:
            raise missing_ffmpeg(self.install_hint)
        return self.ffmpeg

    def command(self) -> list[str]:
        """``ffmpeg`` plus the options every invocation starts with."""
        return [self.require_ffmpeg(), "-hide_banner", "-nostdin", "-loglevel", self.loglevel, *self.global_args]

    def decode_args(self) -> list[str]:
        """Options placed before ``-i``: decoder threads and the user's input arguments."""
        return [*(["-threads", str(self.threads)] if self.threads > 0 else []), *self.input_args]

    def run(
        self,
        argv: list[str],
        *,
        control: JobControl | None = None,
        timeout: float | None = None,
        capture_stdout: bool = False,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        check: bool = True,
        on_stdout_line: Callable[[str], None] | None = None,
        on_stderr_line: Callable[[str], None] | None = None,
    ) -> ProcessResult:
        """Run an already built command with this configuration's environment, priority and timeout."""
        return run_process(
            argv,
            control=control,
            env=self.env,
            timeout=timeout if timeout is not None else self.timeout,
            capture_stdout=capture_stdout,
            stdout_limit=stdout_limit,
            priority=self.priority,
            check=check,
            on_stdout_line=on_stdout_line,
            on_stderr_line=on_stderr_line,
        )


def missing_ffmpeg(install_hint: str = "") -> DependencyMissing:
    """The error shown when FFmpeg is needed but not installed."""
    hint = "Install FFmpeg, or set its location in Settings \u2192 Dependencies."
    if install_hint:
        hint = f"Install it with: {install_hint}\n(The application never runs this for you.) You can also set a custom path in Settings."
    return DependencyMissing("FFmpeg is not installed", hint=hint)


# --------------------------------------------------------------------------- media information
@dataclass(frozen=True, slots=True)
class StreamInfo:
    """One stream of a media file."""

    index: int
    kind: str  # video | audio | subtitle | data | attachment
    codec: str = ""
    codec_long: str = ""
    profile: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    pix_fmt: str = ""
    bit_rate: int = 0
    duration: float = 0.0
    frames: int = 0
    sample_rate: int = 0
    channels: int = 0
    channel_layout: str = ""
    language: str = ""
    title: str = ""
    default: bool = False
    attached_pic: bool = False
    rotation: int = 0
    sar: float = 1.0

    @property
    def display_size(self) -> tuple[int, int]:
        """Size as shown to the viewer: pixel aspect ratio applied, rotation (phone videos) taken into account."""
        width, height = self.width, self.height
        if abs(self.sar - 1.0) > 0.01 and self.sar > 0:
            width = max(1, round(width * self.sar))
        if self.rotation % 180 == 90:
            width, height = height, width
        return width, height

    @property
    def codec_label(self) -> str:
        """Codec with its profile, such as ``"H264 (High)"`` or ``"AAC (LC)"``."""
        name = self.codec.upper() if len(self.codec) <= 5 else self.codec
        return f"{name} ({self.profile})" if self.profile and self.kind in {"video", "audio"} else name

    @property
    def label(self) -> str:
        """Short description such as ``"AAC (LC), stereo, 48 kHz, 128 kb/s"``."""
        parts = [self.codec_label]
        if self.kind == "video":
            parts.append("\u00d7".join(str(n) for n in self.display_size))
            if self.fps:
                parts.append(f"{self.fps:.3g} fps")
        elif self.kind == "audio":
            parts.append(self.channel_layout or (f"{self.channels} ch" if self.channels else ""))
            if self.sample_rate:
                parts.append(f"{self.sample_rate / 1000:g} kHz")
        if self.bit_rate:
            parts.append(human_bitrate(self.bit_rate))
        if self.language and self.language != "und":
            parts.append(self.language)
        if self.title:
            parts.append(f"\u201c{self.title}\u201d")
        return ", ".join(p for p in parts if p)


@dataclass(frozen=True, slots=True)
class MediaInfo:
    """What FFprobe (or its fallbacks) knows about a file."""

    path: Path
    format_name: str = ""
    format_long: str = ""
    duration: float = 0.0
    size: int = 0
    bit_rate: int = 0
    streams: tuple[StreamInfo, ...] = ()
    tags: Mapping[str, str] = field(default_factory=dict)
    source: str = "ffprobe"  # ffprobe | ffmpeg | opencv

    @property
    def video_streams(self) -> tuple[StreamInfo, ...]:
        """Real video streams (cover art is not one)."""
        return tuple(s for s in self.streams if s.kind == "video" and not s.attached_pic)

    @property
    def video(self) -> StreamInfo | None:
        """The first real video stream."""
        found = self.video_streams
        return found[0] if found else None

    @property
    def audio_streams(self) -> tuple[StreamInfo, ...]:
        return tuple(s for s in self.streams if s.kind == "audio")

    @property
    def has_video(self) -> bool:
        return self.video is not None

    @property
    def video_duration(self) -> float:
        """Length of the picture: the video stream's own duration, else the container's."""
        video = self.video
        if video is not None and video.duration > 0:
            return min(video.duration, self.duration) if self.duration > 0 else video.duration
        return self.duration

    @property
    def fps(self) -> float:
        video = self.video
        return video.fps if video is not None else 0.0

    @property
    def frame_count(self) -> int:
        """Number of frames: counted by the container when known, else duration \u00d7 frame rate."""
        video = self.video
        if video is None:
            return 0
        if video.frames > 0:
            return video.frames
        return int(round(self.video_duration * video.fps)) if video.fps > 0 else 0

    def summary_rows(self) -> list[tuple[str, str]]:
        """Label/value pairs for the info panel and the contact sheet header."""
        rows: list[tuple[str, str]] = [("File", self.path.name)]
        if self.format_long or self.format_name:
            rows.append(("Container", self.format_long or self.format_name))
        if self.size:
            rows.append(("Size", human_size(self.size)))
        if self.duration > 0:
            rows.append(("Duration", timecode(self.duration, fraction=self.duration < 3600)))
        video = self.video
        if video is not None:
            rows.append(("Resolution", "\u00d7".join(str(n) for n in video.display_size)))
            if video.fps:
                rows.append(("Frame rate", f"{video.fps:.3f}".rstrip("0").rstrip(".") + " fps"))
            codec = video.codec_long or video.codec
            rows.append(("Video codec", f"{codec} ({video.profile})" if video.profile else codec))
            if video.pix_fmt:
                rows.append(("Pixel format", video.pix_fmt))
            if video.bit_rate:
                rows.append(("Video bitrate", human_bitrate(video.bit_rate)))
        if self.bit_rate:
            rows.append(("Overall bitrate", human_bitrate(self.bit_rate)))
        for number, stream in enumerate(self.audio_streams, start=1):
            rows.append(("Audio" if len(self.audio_streams) == 1 else f"Audio {number}", stream.label))
        return rows


def parse_rate(text: object) -> float:
    """``"30000/1001"`` -> 29.97; ``"0/0"``, ``""`` and garbage -> 0."""
    try:
        if isinstance(text, (int, float)):
            value = float(text)
        else:
            num, _, den = str(text).partition("/")
            value = float(num) / float(den) if den else float(num)
    except (ValueError, ZeroDivisionError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def _parse_ratio(text: object) -> float:
    """``"4:3"`` / ``"4/3"`` -> 1.333; unknown (``"0:1"``, ``"N/A"``) -> 1.0."""
    match = re.fullmatch(r"\s*(\d+)\s*[:/]\s*(\d+)\s*", str(text or ""))
    if not match or not int(match[1]) or not int(match[2]):
        return 1.0
    return int(match[1]) / int(match[2])


def _int(value: object) -> int:
    try:
        return max(0, int(float(str(value))))
    except (ValueError, TypeError, OverflowError):
        return 0


def _float(value: object) -> float:
    try:
        number = float(str(value))
    except (ValueError, TypeError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _tag_duration(tags: Mapping[str, Any]) -> float:
    """Matroska keeps stream durations in a ``DURATION`` tag (``00:00:10.040000000``)."""
    for key, value in tags.items():
        if str(key).upper() == "DURATION":
            match = re.fullmatch(r"(\d+):(\d{2}):(\d{2}(?:\.\d+)?)", str(value).strip())
            if match:
                return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    return 0.0


def _stream_from_json(raw: Mapping[str, Any]) -> StreamInfo:
    tags = {str(k).lower(): str(v) for k, v in (raw.get("tags") or {}).items()}
    kind = str(raw.get("codec_type") or "data")
    disposition = raw.get("disposition") or {}
    rotation = 0
    for side in raw.get("side_data_list") or ():
        if isinstance(side, dict) and "rotation" in side:
            rotation = int(round(_float_signed(side["rotation"]))) % 360
    if not rotation and "rotate" in tags:
        rotation = int(round(_float_signed(tags["rotate"]))) % 360
    fps = parse_rate(raw.get("avg_frame_rate")) or parse_rate(raw.get("r_frame_rate"))
    attached_pic = bool(disposition.get("attached_pic"))
    return StreamInfo(
        index=_int(raw.get("index")),
        kind=kind,
        codec=str(raw.get("codec_name") or ""),
        codec_long=str(raw.get("codec_long_name") or ""),
        profile=str(raw.get("profile") or ""),
        width=_int(raw.get("width")),
        height=_int(raw.get("height")),
        fps=fps if kind == "video" and not attached_pic else 0.0,
        pix_fmt=str(raw.get("pix_fmt") or ""),
        bit_rate=_int(raw.get("bit_rate")),
        duration=_float(raw.get("duration")) or _tag_duration(tags),
        frames=_int(raw.get("nb_frames")),
        sample_rate=_int(raw.get("sample_rate")),
        channels=_int(raw.get("channels")),
        channel_layout=str(raw.get("channel_layout") or ""),
        language=tags.get("language", ""),
        title=tags.get("title", ""),
        default=bool(disposition.get("default")),
        attached_pic=attached_pic,
        rotation=rotation,
        sar=_parse_ratio(raw.get("sample_aspect_ratio")),
    )


def _float_signed(value: object) -> float:
    try:
        number = float(str(value))
    except (ValueError, TypeError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def parse_ffprobe_json(path: Path, data: Mapping[str, Any]) -> MediaInfo:
    """FFprobe's ``-print_format json`` output -> :class:`MediaInfo`."""
    fmt = data.get("format") or {}
    streams = tuple(_stream_from_json(s) for s in data.get("streams") or () if isinstance(s, dict))
    duration = _float(fmt.get("duration")) or max((s.duration for s in streams), default=0.0)
    return MediaInfo(
        path=path,
        format_name=str(fmt.get("format_name") or ""),
        format_long=str(fmt.get("format_long_name") or ""),
        duration=duration,
        size=_int(fmt.get("size")),
        bit_rate=_int(fmt.get("bit_rate")),
        streams=streams,
        tags={str(k): str(v) for k, v in (fmt.get("tags") or {}).items()},
        source="ffprobe",
    )


_RE_DURATION = re.compile(r"Duration:\s*(?:(\d+):(\d{2}):(\d{2}(?:\.\d+)?)|N/A)(?:,\s*start:\s*[-\d.]+)?(?:,\s*bitrate:\s*(\d+)\s*kb/s)?")
_RE_STREAM = re.compile(r"Stream #\d+:(\d+)(?:\[[^\]]*\])?(?:\(([^)]*)\))?:\s*(Video|Audio|Subtitle|Data|Attachment):\s*(.*)")
_RE_SIZE = re.compile(r"(?<![\dx])(\d{2,5})x(\d{2,5})(?=[\s,\[]|$)")
_RE_SAR = re.compile(r"SAR\s+(\d+):(\d+)")
_RE_KBPS = re.compile(r"(\d+)\s*kb/s")
_RE_FPS = re.compile(r"([\d.]+)\s*fps")
_RE_TBR = re.compile(r"([\d.]+)(k?)\s*tbr")
_RE_INPUT = re.compile(r"^Input #\d+,\s*(.*?),\s+from\s")
_RE_HZ = re.compile(r"(\d+)\s*Hz")
_RE_ROTATION = re.compile(r"rotation of (-?[\d.]+) degrees")
_LAYOUTS = ("mono", "stereo", "2.1", "3.0", "4.0", "quad", "5.0", "5.1", "6.1", "7.1", "surround", "downmix")
_PIX_FMT = re.compile(r"^(?:yuvj?|gray|rgb|bgr|argb|rgba|bgra|abgr|nv|p0|pal|monob|monow|gbr|xyz|ya)\w*", re.IGNORECASE)


def parse_ffmpeg_banner(path: Path, text: str) -> MediaInfo:
    """Parse the human readable report of ``ffmpeg -i file`` (used when FFprobe is missing)."""
    duration = 0.0
    bit_rate = 0
    format_name = ""
    streams: list[StreamInfo] = []
    last_video: int | None = None
    for line in text.splitlines():
        stripped = line.strip()
        container = _RE_INPUT.match(stripped)
        if container and not format_name:
            format_name = container[1]
            continue
        match = _RE_DURATION.search(stripped)
        if match and stripped.startswith("Duration:"):
            if match[1] is not None:
                duration = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
            bit_rate = _int(match[4]) * 1000 if match[4] else 0
            continue
        stream = _RE_STREAM.search(stripped)
        if stream:
            streams.append(_stream_from_banner(int(stream[1]), stream[2] or "", stream[3].lower(), stream[4]))
            last_video = len(streams) - 1 if stream[3] == "Video" else last_video
            continue
        rotation = _RE_ROTATION.search(stripped)
        if rotation and last_video is not None:
            streams[last_video] = replace(streams[last_video], rotation=int(round(float(rotation[1]))) % 360)
    if not streams and not duration:
        raise ToolError(f"{path.name} is not a media file FFmpeg understands", hint="The file may be corrupted or in an unsupported format.")
    size = 0
    try:
        size = path.stat().st_size
    except OSError:
        pass
    return MediaInfo(
        path=path, format_name=format_name, duration=duration, size=size, bit_rate=bit_rate, streams=tuple(streams), source="ffmpeg"
    )


def _banner_profile(kind: str, name: str, text: str) -> str:
    """The parenthesised word after the codec name, when it is a real profile (``LC``, ``High``)."""
    if kind not in {"video", "audio"} or not text or re.search(r"0x|/", text):
        return ""
    # "mp3 (mp3float)" names the decoder, not a profile.
    return "" if text.lower().startswith(name.lower()) else text


def _stream_from_banner(index: int, language: str, kind: str, body: str) -> StreamInfo:
    codec = re.match(r"([\w.\-]+)(?:\s*\(([^)]*)\))?", body)
    name = codec[1] if codec else ""
    profile = _banner_profile(kind, name, codec[2] if codec and codec[2] else "")
    kbps = _RE_KBPS.search(body)
    common: dict[str, Any] = {
        "index": index,
        "kind": kind,
        "codec": name,
        "profile": profile,
        "language": language if len(language) <= 3 else "",
        "bit_rate": _int(kbps[1]) * 1000 if kbps else 0,
        "default": "(default)" in body,
    }
    if kind == "video":
        # Skip the "(avc1 / 0x31637661)" tag and the colour description, then look for WxH.
        cleaned = re.sub(r"\([^)]*\)", "", body)
        size = _RE_SIZE.search(cleaned)
        sar = _RE_SAR.search(body)
        rate = _RE_FPS.search(body)
        fps = _float(rate[1]) if rate else 0.0
        if not fps and (tbr := _RE_TBR.search(body)):
            fps = _float(tbr[1]) * (1000 if tbr[2] else 1)
        attached_pic = "(attached pic)" in body
        pix = next((p.strip() for p in cleaned.split(",")[1:3] if _PIX_FMT.match(p.strip())), "")
        return StreamInfo(
            **common,
            width=int(size[1]) if size else 0,
            height=int(size[2]) if size else 0,
            fps=0.0 if attached_pic else fps,
            pix_fmt=pix.split("(")[0].strip(),
            sar=_parse_ratio(f"{sar[1]}:{sar[2]}") if sar else 1.0,
            attached_pic=attached_pic,
        )
    if kind == "audio":
        hz = _RE_HZ.search(body)
        layout = next((p.strip() for p in body.split(",") if p.strip().split("(")[0] in _LAYOUTS), "")
        channels = {"mono": 1, "stereo": 2, "quad": 4}.get(layout.split("(")[0], 0)
        if not channels:
            match = re.match(r"(\d+)\.(\d+)", layout)
            channels = int(match[1]) + int(match[2]) if match else 0
        return StreamInfo(**common, sample_rate=int(hz[1]) if hz else 0, channel_layout=layout, channels=channels)
    return StreamInfo(**common)


def _probe_opencv(path: Path, install_hint: str = "") -> MediaInfo:
    """Last resort without FFmpeg: width/height/fps/frames from OpenCV."""
    try:
        import cv2  # type: ignore[import-not-found]
    except ImportError as exc:
        raise missing_ffmpeg(install_hint) from exc
    capture = cv2.VideoCapture(path_arg(path))
    try:
        if not capture.isOpened():
            raise ToolError(f"{path.name} could not be opened", hint="The file is not a video OpenCV can read; install FFmpeg for wider format support.")
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
        frames = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fourcc = int(capture.get(cv2.CAP_PROP_FOURCC) or 0)
        codec = "".join(chr((fourcc >> (8 * i)) & 0xFF) for i in range(4)).strip().lower() if fourcc else ""
        stream = StreamInfo(
            index=0, kind="video", codec=codec if codec.isprintable() else "",
            width=int(capture.get(cv2.CAP_PROP_FRAME_WIDTH) or 0), height=int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0),
            fps=fps if math.isfinite(fps) and fps > 0 else 0.0, frames=max(0, frames),
        )
    finally:
        capture.release()
    duration = frames / stream.fps if stream.fps and frames > 0 else 0.0
    size = path.stat().st_size
    return MediaInfo(path=path, duration=duration, size=size, bit_rate=int(size * 8 / duration) if duration else 0, streams=(stream,), source="opencv")


_FRIENDLY_ERRORS: tuple[tuple[str, str, str], ...] = (
    ("moov atom not found", "is incomplete (the index at the end of the file is missing)", "The recording was probably interrupted; try repairing the file first."),
    ("invalid data found when processing input", "is not a valid media file", "The file is corrupted, truncated or not a video/audio file."),
    ("no such file or directory", "was not found", "Check that the file still exists."),
    ("permission denied", "cannot be read (permission denied)", "Check the file permissions."),
    ("no space left on device", "could not be written: the disk is full", "Free some space or choose another output folder."),
    ("unknown encoder", "needs an encoder this FFmpeg build does not have", "Install a full FFmpeg build or choose another codec."),
    ("unrecognized option", "was rejected by FFmpeg: an option is not supported", "Check your custom FFmpeg arguments in Settings \u2192 Advanced."),
    ("option not found", "was rejected by FFmpeg: an option is not supported", "Check your custom FFmpeg arguments in Settings \u2192 Advanced."),
    ("cannot allocate memory", "needs more memory than is available", "Close other applications or lower the resolution."),
)


def friendly_error(exc: ProcessError, subject: str) -> ToolError:
    """Translate FFmpeg's terse messages into something a user can act on (technical text goes to ``detail``)."""
    text = f"{exc.message}\n{exc.detail}".lower()
    for needle, message, hint in _FRIENDLY_ERRORS:
        if needle in text:
            return ToolError(f"{subject} {message}", hint=hint, detail=exc.detail or exc.message)
    return ToolError(exc.message, hint=exc.hint, detail=exc.detail)


def probe(path: Path | str, cfg: FFmpegConfig, *, control: JobControl | None = None) -> MediaInfo:
    """Read duration, streams and bit rates of ``path``.

    Raises :class:`ToolError` when the file is missing/unreadable/not media and
    :class:`DependencyMissing` when no backend can read it at all.
    """
    file = Path(path)
    try:
        if not file.is_file():
            raise ToolError(f"{file.name} was not found" if not file.exists() else f"{file.name} is not a file")
    except OSError as exc:
        raise ToolError(f"{file.name} cannot be read: {exc.strerror or exc}") from exc
    try:
        if cfg.ffprobe:
            return _probe_ffprobe(file, cfg, control)
        if cfg.ffmpeg:
            return _probe_ffmpeg(file, cfg, control)
    except ProcessError as exc:
        raise friendly_error(exc, file.name) from exc
    return _probe_opencv(file, cfg.install_hint)


def _probe_ffprobe(file: Path, cfg: FFmpegConfig, control: JobControl | None) -> MediaInfo:
    assert cfg.ffprobe
    argv = [cfg.ffprobe, "-v", "error", "-hide_banner", "-print_format", "json", "-show_format", "-show_streams", "-i", path_arg(file)]
    result = cfg.run(argv, control=control, timeout=PROBE_TIMEOUT, capture_stdout=True)
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise ToolError(f"FFprobe returned unreadable output for {file.name}") from exc
    info = parse_ffprobe_json(file, data)
    if not info.streams:
        raise ToolError(f"{file.name} contains no media streams", hint="The file is empty, corrupted or not a media file.")
    return info


def _probe_ffmpeg(file: Path, cfg: FFmpegConfig, control: JobControl | None) -> MediaInfo:
    # `ffmpeg -i file` without an output prints the report and exits with status 1.
    argv = [cfg.require_ffmpeg(), "-hide_banner", "-nostdin", "-i", path_arg(file)]
    result = cfg.run(argv, control=control, timeout=PROBE_TIMEOUT, check=False)
    text = "\n".join(result.stderr_tail)
    if "Invalid data found" in text or "moov atom not found" in text:
        raise ProcessError(f"{file.name} could not be read", detail=text)
    return parse_ffmpeg_banner(file, text)


def keyframe_times(
    path: Path | str,
    cfg: FFmpegConfig,
    stream_index: int,
    *,
    start: float = 0.0,
    end: float | None = None,
    control: JobControl | None = None,
) -> list[float]:
    """Presentation times (seconds) of the keyframes of one video stream, sorted, within ``[start, end]``.

    Reads packet headers only (no decoding). Needs FFprobe.
    """
    if not cfg.ffprobe:
        raise DependencyMissing(
            "FFprobe is needed to find keyframes",
            hint="Install FFmpeg (FFprobe is part of it) or choose another extraction mode.",
        )
    argv = [cfg.ffprobe, "-v", "error", "-select_streams", str(stream_index), "-show_entries", "packet=pts_time,flags", "-of", "csv=print_section=0"]
    if start > 0 or end is not None:
        interval = f"{max(0.0, start):.3f}%" + (f"{end:.3f}" if end is not None else "")
        argv += ["-read_intervals", interval]
    argv += ["-i", path_arg(path)]
    found: list[float] = []

    def collect(line: str) -> None:
        time_text, _, flags = line.partition(",")
        if flags.startswith("K"):
            try:
                value = float(time_text)
            except ValueError:  # "N/A": the packet has no timestamp
                return
            if math.isfinite(value):
                found.append(value)

    try:
        cfg.run(argv, control=control, timeout=KEYFRAME_TIMEOUT, on_stdout_line=collect)
    except ProcessError as exc:
        raise friendly_error(exc, Path(path).name) from exc
    tolerance = 1e-6
    return sorted({t for t in found if t >= start - tolerance and (end is None or t <= end + tolerance)})
