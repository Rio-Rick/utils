"""Video to Contact Sheet: frames of a video arranged on one (or several) big pictures and/or saved one by one.

The tool only wires the pieces together: :mod:`app.engines.frames` plans and extracts the frames,
:mod:`app.engines.contact_sheet` arranges them and :mod:`app.engines.image_engine` encodes the
pictures. Every sheet page is encoded as soon as it is full, so memory use does not grow with the
length of the video.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from app.core.config_schema import Kind, Setting
from app.core.control import JobControl
from app.core.errors import ToolError
from app.core.formatting import human_bitrate, human_size, parse_timecode, timecode
from app.core.naming import OutputPlanner, OutputTarget, check_template, template_fields
from app.engines import image_engine
from app.engines.contact_sheet import (
    DEFAULT_MAX_SIDE,
    FIT_MODES,
    FORMAT_MAX_SIDE,
    MAX_FONT_SIZE,
    MAX_GRID,
    MAX_THUMB,
    MIN_FONT_SIZE,
    MIN_THUMB,
    POSITIONS,
    SheetComposer,
    SheetHeader,
    SheetLayout,
    SheetPage,
    SheetStyle,
    clock_decimals,
    format_clock,
)
from app.engines.ffmpeg_engine import (
    VIDEO_EXTENSIONS,
    FFmpegConfig,
    MediaInfo,
    keyframe_times,
    probe,
)
from app.engines.frames import (
    EXTRACT_MODES,
    ExtractionSpec,
    FramePlan,
    FrameSource,
    PlannedFrame,
    VideoPreview,
    open_frame_source,
    parse_timestamps,
    plan_frames,
    thin,
    validate_spec,
)
from app.engines.image_engine import (
    OUTPUT_FORMATS,
    ConvertSettings,
    FormatInfo,
    Prepared,
    write_prepared,
)
from app.tools.base import (
    BatchTool,
    Category,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
)

if TYPE_CHECKING:
    from app.core.services import Services

PREVIEW_FRAMES = 6  # frames shown next to the settings
PREVIEW_SIDE = 240  # longest side of a preview frame
GIVE_UP_AFTER = 5  # consecutive failures at the start that end the item early
_FORMATS = ("png", "jpeg", "webp")
_RESOLUTIONS = ("original", "2160", "1440", "1080", "720", "480", "360", "240")
_DECIMALS = ("auto", "0", "1", "2", "3")
_RESAMPLE = Image.Resampling.LANCZOS

# Sample values that let a naming template be checked before any work starts (an int allows {page:02d}).
SHEET_FIELDS: dict[str, Any] = {"page": 1, "pages": 1, "format": "jpg", "columns": 5, "rows": 5, "width": 1664, "height": 1000, "frames": 25}
FRAME_FOLDER_FIELDS: dict[str, Any] = {"format": "jpg", "frames": 25}
FRAME_FILE_FIELDS: dict[str, Any] = {"n": 1, "frame": 0, "timestamp": "00-00-00", "format": "jpg"}

_MODE_LABELS = {
    "count": "Number of images",
    "seconds": "Every X seconds",
    "frames": "Every X frames",
    "timestamps": "Specific timestamps",
    "keyframes": "Keyframes",
    "auto": "Automatic interval",
}


def _timecode_problem(value: str) -> str | None:
    if not value.strip():
        return None
    try:
        parse_timecode(value)
    except ValueError:
        return "Use seconds (90), minutes:seconds (1:30) or hours:minutes:seconds (1:02:03). Empty = the default."
    return None


def _timestamps_problem(value: str) -> str | None:
    if not value.strip():
        return None
    try:
        parse_timestamps(value)
    except ToolError as exc:
        return exc.message
    return None


def _thumb_problem(value: int) -> str | None:
    if value and value < MIN_THUMB:
        return f"Use 0 (automatic) or at least {MIN_THUMB} px."
    return None


def _output_options() -> tuple[Setting, ...]:
    """The shared output options with defaults that suit sheets (their own folder and a ``_sheet`` suffix)."""
    own = {
        "output.subfolder_name": {
            "default": "contact_sheets",
            "help": "Used when the location is 'sub-folder'. Sheets and the folders of saved frames go here.",
        },
        "output.naming_template": {
            "default": "{name}_sheet",
            "help": (
                "Name of the sheet file without extension. Fields: {name} {ext} {index} {date} {time} {datetime} {parent}, "
                "plus {page} {pages} {columns} {rows} {width} {height} {frames} {format}. With several sheets and no "
                "{page} in the template, _01, _02 ... is added."
            ),
        },
    }
    return tuple(replace(s, inherit=None, **own[s.key]) if s.key in own else s for s in output_settings())


OPTIONS: tuple[Setting, ...] = (
    Setting("extract.mode", Kind.CHOICE, "count", "Pick frames by",
            "How the frames are chosen. 'Number of images' takes evenly spread frames, 'Automatic interval' a round "
            "spacing (5 s, 30 s, 5 min ...) that gives about the wanted number, 'Keyframes' the frames the video "
            "itself marks as keyframes (needs FFprobe).",
            choices=EXTRACT_MODES, choice_labels=_MODE_LABELS, group="Frames"),
    Setting("extract.count", Kind.INT, 25, "Number of images", "Frames at the centres of equal parts of the video.",
            minimum=1, maximum=5000, group="Frames", visible_if={"extract.mode": ("count",)}),
    Setting("extract.interval_seconds", Kind.FLOAT, 10.0, "Every", "One frame every this many seconds.",
            minimum=0.04, maximum=86_400, unit="s", group="Frames", visible_if={"extract.mode": ("seconds",)}),
    Setting("extract.interval_frames", Kind.INT, 250, "Every", "One frame every this many video frames.",
            minimum=1, maximum=10_000_000, unit="frames", group="Frames", visible_if={"extract.mode": ("frames",)}),
    Setting("extract.timestamps", Kind.STR, "", "Timestamps",
            "Times to extract, separated by commas or spaces: 90, 1:30, 0:02:15.5 or 1h2m3s.",
            group="Frames", visible_if={"extract.mode": ("timestamps",)}, validator=_timestamps_problem),
    Setting("extract.auto_target", Kind.INT, 25, "Aim for about",
            "The interval is rounded to a convenient value, so the number of images is only approximately this.",
            minimum=1, maximum=1000, unit="images", group="Frames", visible_if={"extract.mode": ("auto",)}),
    Setting("range.start", Kind.STR, "", "Start at",
            "Only use the video from this time on: 90, 1:30 or 1:02:03. Empty = the beginning.",
            group="Frames", validator=_timecode_problem),
    Setting("range.end", Kind.STR, "", "End at",
            "Only use the video up to this time. Empty = the end of the video.",
            group="Frames", validator=_timecode_problem),
    Setting("extract.max_frames", Kind.INT, 400, "Frame limit",
            "Refuse to extract more frames than this (protects against a typo such as an interval of 0.1 s).",
            minimum=1, maximum=5000, advanced=True, group="Frames"),
    Setting("extract.fast_seek", Kind.BOOL, False, "Fast seeking",
            "Take the keyframe before each time instead of decoding up to the exact frame. Much faster on long "
            "videos with sparse keyframes, but the pictures can be a second or two earlier than their label.",
            advanced=True, group="Frames"),

    Setting("sheet.generate", Kind.BOOL, True, "Create contact sheet",
            "Arrange the frames on one big picture (several when 'Rows per sheet' is set).", group="Result"),
    Setting("frames.save", Kind.BOOL, False, "Save individual frames",
            "Also write every frame as its own picture into a folder next to the sheet.", group="Result"),
    Setting("frames.resolution", Kind.CHOICE, "original", "Frame resolution",
            "Height of the saved frames. Frames are never enlarged. The contact sheet is not affected.",
            choices=_RESOLUTIONS,
            choice_labels={"original": "Original size", "2160": "2160p (4K)", "1440": "1440p", "1080": "1080p (Full HD)",
                           "720": "720p (HD)", "480": "480p", "360": "360p", "240": "240p"},
            group="Result", visible_if={"frames.save": (True,)}),
    Setting("frames.folder_template", Kind.STR, "{name}_frames", "Frames folder name",
            "Fields: {name} {ext} {index} {date} {time} {datetime} {parent} {format} {frames}.",
            advanced=True, group="Result", visible_if={"frames.save": (True,)}),
    Setting("frames.file_template", Kind.STR, "{name}_{n:04d}_{timestamp}", "Frame file name",
            "File name without extension. Fields: {n} (1, 2, 3 ...), {frame} (frame number in the video), "
            "{timestamp} (00-01-23) and {format}, plus the standard ones. {n:04d} pads with zeros. "
            "_{n:04d} is added when the template has none of {n}, {frame}, {timestamp}.",
            advanced=True, group="Result", visible_if={"frames.save": (True,)}),

    Setting("grid.columns", Kind.INT, 5, "Columns", "Thumbnails per row. 0 = automatic (about square).",
            minimum=0, maximum=MAX_GRID, group="Grid"),
    Setting("grid.rows", Kind.INT, 0, "Rows per sheet",
            "0 = as many rows as the frames need, on one sheet. A number limits the rows of a sheet; "
            "more sheets are made when the frames do not fit.",
            minimum=0, maximum=MAX_GRID, group="Grid"),

    Setting("thumb.width", Kind.INT, 320, "Thumbnail width",
            "0 = automatic: follow the height, or 320 px when the height is automatic too.",
            minimum=0, maximum=MAX_THUMB, unit="px", group="Thumbnails", validator=_thumb_problem),
    Setting("thumb.height", Kind.INT, 0, "Thumbnail height",
            "0 = automatic: follow the video's aspect ratio. With both set, 'Image fit' decides what happens to frames "
            "that do not have the same aspect ratio.",
            minimum=0, maximum=MAX_THUMB, unit="px", advanced=True, group="Thumbnails", validator=_thumb_problem),
    Setting("thumb.fit", Kind.CHOICE, "fit", "Image fit",
            "fit: the whole frame, with bars where it does not fill the box. fill: fill the box and crop the rest. "
            "stretch: force the box size (distorts). Only matters when width and height are both set.",
            choices=FIT_MODES, choice_labels={"fit": "Fit (letterbox)", "fill": "Fill (crop)", "stretch": "Stretch"},
            advanced=True, group="Thumbnails"),
    Setting("thumb.background", Kind.COLOR, "#000000", "Letterbox colour",
            "Colour of the bars around a frame that is 'fitted' into a box of another shape.",
            advanced=True, group="Thumbnails"),

    Setting("overlay.timestamp", Kind.BOOL, True, "Timestamp on each frame", "Show the time of the frame in a corner.",
            group="Labels"),
    Setting("overlay.frame_number", Kind.BOOL, False, "Frame number on each frame",
            "Show the frame number (#1234) next to the time. Needs a video with a known frame rate.", group="Labels"),
    Setting("header.enabled", Kind.BOOL, True, "Header with file information",
            "File name, size, duration, resolution, frame rate and codecs above the frames.", group="Labels"),
    Setting("overlay.position", Kind.CHOICE, "bottom_right", "Label position", "Corner of the thumbnail the labels go to.",
            choices=POSITIONS,
            choice_labels={"top_left": "Top left", "top_right": "Top right", "bottom_left": "Bottom left",
                           "bottom_right": "Bottom right"}, advanced=True, group="Labels"),
    Setting("overlay.time_decimals", Kind.CHOICE, "auto", "Timestamp precision",
            "Decimals in the time labels. Automatic adds them only when frames are less than a second apart.",
            choices=_DECIMALS,
            choice_labels={"auto": "Automatic", "0": "00:01:23", "1": "00:01:23.5", "2": "00:01:23.50", "3": "00:01:23.500"},
            advanced=True, group="Labels", visible_if={"overlay.timestamp": (True,)}),
    Setting("font.size", Kind.INT, 14, "Font size", "Size of the labels (and the header text).",
            minimum=MIN_FONT_SIZE, maximum=MAX_FONT_SIZE, unit="px", advanced=True, group="Labels"),
    Setting("font.color", Kind.COLOR, "#ffffff", "Font colour", "", advanced=True, group="Labels"),
    Setting("font.background", Kind.COLOR, "#000000b3", "Label background",
            "Colour behind each label; the last two digits are the opacity (00 = transparent, ff = solid).",
            advanced=True, group="Labels"),
    Setting("font.family", Kind.STR, "", "Font",
            "A font name such as 'DejaVu Sans' or the path of a .ttf / .otf file. Empty = the system's sans-serif font.",
            advanced=True, group="Labels"),

    Setting("layout.background", Kind.COLOR, "#202124", "Sheet background", "Colour of the sheet around the thumbnails.",
            group="Layout"),
    Setting("layout.spacing", Kind.INT, 8, "Spacing", "Gap between thumbnails.",
            minimum=0, maximum=500, unit="px", advanced=True, group="Layout"),
    Setting("layout.padding", Kind.INT, 16, "Outer padding", "Margin between the thumbnails and the edge of the sheet.",
            minimum=0, maximum=1000, unit="px", advanced=True, group="Layout"),
    Setting("border.width", Kind.INT, 0, "Border width", "A frame drawn around every thumbnail. 0 = none.",
            minimum=0, maximum=100, unit="px", advanced=True, group="Layout"),
    Setting("border.color", Kind.COLOR, "#ffffff", "Border colour", "", advanced=True, group="Layout"),

    Setting("format", Kind.CHOICE, "jpeg", "Picture format",
            "Format of the sheet and of saved frames. JPEG gives the smallest files for photos, PNG is lossless.",
            choices=_FORMATS, choice_labels={key: OUTPUT_FORMATS[key].label for key in _FORMATS}, group="Format"),
    Setting("quality", Kind.INT, 90, "Quality", "Quality of JPEG and WebP pictures. Higher means larger, better looking files.",
            minimum=1, maximum=100, unit="%", group="Format", visible_if={"format": ("jpeg", "webp")}),
    *_output_options(),
)


# --------------------------------------------------------------------------- options -> engine objects
def _timecode(text: object) -> float:
    value = str(text or "").strip()
    return parse_timecode(value) if value else 0.0


def spec_from_options(options: Mapping[str, Any]) -> ExtractionSpec:
    """Resolved tool options -> which frames to extract. Raises :class:`ToolError` for unreadable times."""
    try:
        start, end = _timecode(options["range.start"]), _timecode(options["range.end"])
    except ValueError:
        raise ToolError("Invalid start or end time", hint="Use seconds (90), minutes:seconds (1:30) or hours:minutes:seconds (1:02:03).") from None
    return ExtractionSpec(
        mode=str(options["extract.mode"]),
        interval_seconds=float(options["extract.interval_seconds"]),
        interval_frames=int(options["extract.interval_frames"]),
        count=int(options["extract.count"]),
        timestamps=str(options["extract.timestamps"]),
        start=start,
        end=end,
        max_frames=int(options["extract.max_frames"]),
        auto_target=int(options["extract.auto_target"]),
    )


def style_from_options(options: Mapping[str, Any], times: tuple[float, ...] | list[float] = ()) -> SheetStyle:
    """Resolved tool options -> the look of the sheet. ``times`` (the planned frame times) settles an automatic precision."""
    choice = str(options["overlay.time_decimals"])
    decimals = clock_decimals(times) if choice == "auto" else int(choice)
    return SheetStyle(
        columns=int(options["grid.columns"]),
        rows=int(options["grid.rows"]),
        thumb_width=int(options["thumb.width"]),
        thumb_height=int(options["thumb.height"]),
        fit=str(options["thumb.fit"]),
        cell_background=str(options["thumb.background"]),
        spacing=int(options["layout.spacing"]),
        padding=int(options["layout.padding"]),
        background=str(options["layout.background"]),
        border_width=int(options["border.width"]),
        border_color=str(options["border.color"]),
        timestamp=bool(options["overlay.timestamp"]),
        frame_number=bool(options["overlay.frame_number"]),
        time_decimals=decimals,
        overlay_position=str(options["overlay.position"]),
        font_family=str(options["font.family"]),
        font_size=int(options["font.size"]),
        font_color=str(options["font.color"]),
        font_background=str(options["font.background"]),
        header=bool(options["header.enabled"]),
    )


def plan_for(info: MediaInfo, cfg: FFmpegConfig, options: Mapping[str, Any], control: JobControl | None = None) -> FramePlan:
    """The frames the options select in this video (reads the keyframe list first when that mode is chosen)."""
    video = info.video
    if video is None:
        raise ToolError(f"{info.path.name} has no video stream", hint="This file contains no picture. Choose a video file.")
    spec = spec_from_options(options)
    keyframes = None
    if spec.mode == "keyframes":
        keyframes = keyframe_times(info.path, cfg, video.index, start=spec.start, end=spec.end or None, control=control)
    return plan_frames(info.video_duration, info.fps, spec, keyframes)


def header_for(info: MediaInfo) -> SheetHeader:
    """The file name and the facts shown above the frames."""
    details: list[str] = []
    if info.size:
        details.append(f"Size: {human_size(info.size)}")
    if info.video_duration > 0:
        details.append(f"Duration: {timecode(info.video_duration)}")
    video = info.video
    if video is not None:
        details.append("Resolution: " + "\u00d7".join(str(n) for n in video.display_size))
        if video.fps:
            details.append("Frame rate: " + f"{video.fps:.3f}".rstrip("0").rstrip(".") + " fps")
        bitrate = video.bit_rate or info.bit_rate
        details.append(f"Video: {video.codec_label}" + (f", {human_bitrate(bitrate)}" if bitrate else ""))
    if info.audio_streams:
        details.append(f"Audio: {info.audio_streams[0].label}")
    return SheetHeader(info.path.name, tuple(details))


def frames_size(display: tuple[int, int], resolution: str) -> tuple[int, int]:
    """Size of a saved frame: ``resolution`` is the wanted height; a frame is never enlarged."""
    if resolution == "original" or int(resolution) >= display[1]:
        return display
    height = int(resolution)
    return max(1, round(display[0] * height / display[1])), height


def with_page_suffix(template: str, pages: int) -> str:
    """Sheets need distinct names: add ``_{page:02d}`` when there are several and the template has no ``{page}``."""
    return f"{template}_{{page:02d}}" if pages > 1 and "page" not in template_fields(template) else template


def with_frame_suffix(template: str) -> str:
    """Frames need distinct names: add ``_{n:04d}`` when the template has no field that varies per frame."""
    return template if template_fields(template) & {"n", "frame", "timestamp"} else f"{template}_{{n:04d}}"


def file_clock(seconds: float, decimals: int) -> str:
    """``83.5`` -> ``"00-01-23"`` (``"00-01-23.5"`` with a decimal): a time that is safe in a file name."""
    return format_clock(seconds, decimals).replace(":", "-")


def sheet_fields(layout: SheetLayout, number: int, frames: int, size: tuple[int, int], extension: str) -> dict[str, Any]:
    """Template fields of sheet ``number``, which holds ``frames`` frames and is ``size`` pixels large."""
    return {
        "page": number,
        "pages": layout.pages,
        "format": extension,
        "columns": layout.columns,
        "rows": layout.rows_for(frames),
        "width": size[0],
        "height": size[1],
        "frames": frames,
    }


def preview_size(display: tuple[int, int]) -> tuple[int, int]:
    """Size of a preview frame: at most :data:`PREVIEW_SIDE` px on the longest side, never enlarged."""
    scale = min(1.0, PREVIEW_SIDE / max(1, max(display)))
    return max(1, round(display[0] * scale)), max(1, round(display[1] * scale))


# --------------------------------------------------------------------------- the tool
@register_tool
class ContactSheet(BatchTool):
    """Turn a video into a contact sheet and/or a folder of frames."""

    id = "video.contact_sheet"
    name = "Video to Contact Sheet"
    description = "Extract frames from a video and arrange them on one big picture, or save them one by one."
    category = Category.VIDEO
    icon = "film"
    keywords = ("video", "frames", "thumbnails", "contact sheet", "storyboard", "screenshots", "grid", "mosaic", "preview", "extract", "keyframes")
    config_domain = "contact_sheet"
    config_section = ""
    config_title = "Contact sheet"
    requires = ("ffmpeg|opencv",)
    options = OPTIONS
    input_extensions = VIDEO_EXTENSIONS
    preview = "frames"
    file_hint = "Drop videos (MP4, MKV, MOV, WebM, AVI ...) or folders of videos"
    order = 10

    @classmethod
    def available_choices(cls, key: str) -> tuple[str, ...] | None:
        if key == "format":
            usable = set(image_engine.available_output_formats())
            return tuple(name for name in _FORMATS if name in usable)
        return None

    def check_options(self, options: Mapping[str, Any]) -> None:
        sheet, frames = bool(options["sheet.generate"]), bool(options["frames.save"])
        if not (sheet or frames):
            raise ToolError("Nothing to create", hint="Turn on 'Create contact sheet' and/or 'Save individual frames'.")
        validate_spec(spec_from_options(options))
        style_from_options(options).validate()
        if str(options["format"]) not in image_engine.available_output_formats():
            label = OUTPUT_FORMATS[str(options["format"])].label
            raise ToolError(f"{label} pictures cannot be written on this system", hint="Choose another picture format.")
        if sheet:
            check_template(str(options["output.naming_template"]), SHEET_FIELDS)
        if frames:
            check_template(str(options["frames.folder_template"]), FRAME_FOLDER_FIELDS)
            check_template(str(options["frames.file_template"]), FRAME_FILE_FIELDS)

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        if item.source is None:
            raise ToolError("No input file")
        return _SheetRun(item, options, ctx).run()

    def make_preview(self, source: Path, options: Mapping[str, Any], services: Services, control: JobControl) -> VideoPreview:
        cfg = FFmpegConfig.from_services(services)
        info = probe(source, cfg, control=control)
        if info.video is None:
            return VideoPreview(info, (), 0, ("This file has no video stream.",))
        try:
            plan = plan_for(info, cfg, options, control)
        except ToolError as exc:  # the video's facts are still worth showing
            return VideoPreview(info, (), 0, (exc.message,))
        reader = open_frame_source(source, cfg, info, control=control, fast_seek=bool(options["extract.fast_seek"]))
        shown: list[tuple[float, Image.Image]] = []
        try:
            display = _display_size(reader, info)
            max_pixels = int(services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
            if reader.backend == "opencv" and max_pixels and display[0] * display[1] > max_pixels:
                raise ToolError(
                    f"{source.name} is too large for the OpenCV frame reader",
                    hint="Install FFmpeg or raise 'advanced.limits.max_image_pixels' in Settings.",
                )
            size = preview_size(display)
            for seconds in thin(plan.times, PREVIEW_FRAMES):
                control.check()
                image = reader.frame_at(seconds, size)
                if image is not None:
                    shown.append((seconds, image))
        finally:
            reader.close()
        notes = list(plan.notes)
        if not shown and reader.last_error is not None:
            notes.append(reader.last_error.message)
        return VideoPreview(info, tuple(shown), len(plan), tuple(notes))


def _display_size(reader: FrameSource, info: MediaInfo) -> tuple[int, int]:
    """Size of the video as shown (the frame source's, else the probe's)."""
    size = reader.display_size
    if min(size) <= 0 and info.video is not None:
        size = info.video.display_size
    if min(size) <= 0:
        raise ToolError(f"The picture size of {info.path.name} could not be determined", hint="The file may be damaged.")
    return size[0], size[1]


# --------------------------------------------------------------------------- one video
@dataclass(frozen=True, slots=True)
class _SheetFile:
    """A finished sheet."""

    path: Path
    size: tuple[int, int]
    frames: int
    bytes: int


class _SheetRun:
    """Everything done for one video. The files it wrote are removed again when it fails or is cancelled."""

    def __init__(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> None:
        assert item.source is not None  # noqa: S101 - checked by the caller
        self.item, self.options, self.ctx = item, options, ctx
        self.source: Path = item.source
        self.index = int(item.extra.get("index", 1))
        fallback = str(ctx.services.config.get("app", "directories.output", "") or "")
        self.planner = OutputPlanner.from_options(options, fallback_directory=fallback)
        self.fmt: FormatInfo = OUTPUT_FORMATS[str(options["format"])]
        quality = int(options["quality"])
        # Text on a sheet stays crisp without chroma subsampling; photographs do not need it.
        self.sheet_settings = ConvertSettings(format=self.fmt.key, quality=quality, jpeg_subsampling="4:4:4")
        self.frame_settings = ConvertSettings(format=self.fmt.key, quality=quality, jpeg_subsampling="4:2:0")
        self.sheet_planner = self.planner
        self.frame_planner: OutputPlanner | None = None
        self.frames_target: OutputTarget | None = None
        self.frames_dir: Path | None = None
        self.frame_size = (0, 0)
        self.file_decimals = 0
        self.written: list[Path] = []
        self._backup_dirs: dict[Path, Path] = {}
        self._backups: dict[Path, Path] = {}
        self._managed_outputs: set[Path] = set()
        self.sheets: list[_SheetFile] = []
        self.frame_bytes = 0
        self.frames_saved = 0
        self.notes: list[str] = []

    def run(self) -> ItemResult:
        try:
            return self._execute()
        except BaseException as exc:  # a failed or cancelled video leaves no half-finished set behind
            errors = self._rollback()
            if errors:
                detail = "\n".join((f"Original error: {exc}", *errors))
                raise ToolError(
                    "Processing failed and output rollback was incomplete",
                    detail=detail,
                    hint="Inspect the output folder; saved originals are kept in hidden .lmt-backup-* folders.",
                ) from exc
            raise

    def _backup_existing(self, path: Path) -> None:
        """Keep an existing result until this multi-file job has completed successfully."""
        absolute = Path(os.path.abspath(path))
        if absolute in self._managed_outputs:
            return
        self._managed_outputs.add(absolute)
        if self.planner.overwrite != "overwrite" or not (absolute.exists() or absolute.is_symlink()):
            return

        backup_dir = self._backup_dirs.get(absolute.parent)
        if backup_dir is None:
            try:
                backup_dir = Path(tempfile.mkdtemp(prefix=".lmt-backup-", dir=absolute.parent))
            except OSError as exc:
                raise ToolError(
                    f"Could not protect the existing output {absolute.name}: {exc.strerror or exc}",
                    hint="Check that the output folder is writable and has enough free space.",
                ) from exc
            self._backup_dirs[absolute.parent] = backup_dir

        backup = backup_dir / absolute.name
        try:
            os.link(absolute, backup, follow_symlinks=False)
        except OSError:
            try:
                shutil.copy2(absolute, backup, follow_symlinks=False)
            except OSError as exc:
                with contextlib.suppress(OSError):
                    backup.unlink()
                raise ToolError(
                    f"Could not protect the existing output {absolute.name}: {exc.strerror or exc}",
                    hint="Check that the output folder is writable and has enough free space.",
                ) from exc
        self._backups[absolute] = backup

    def _rollback(self) -> list[str]:
        errors: list[str] = []
        for path in self.written:
            absolute = Path(os.path.abspath(path))
            if absolute in self._backups:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                errors.append(f"Could not remove new output {path.name}: {exc.strerror or exc}")
        for original, backup in reversed(tuple(self._backups.items())):
            try:
                os.replace(backup, original)
            except OSError as exc:
                errors.append(f"Could not restore existing output {original.name}: {exc.strerror or exc}")
        if self.frames_target is not None:
            self.frames_target.discard()  # removes the folder only while it is empty
        for directory in self._backup_dirs.values():
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                errors.append(f"Could not remove temporary backup folder {directory.name}: {exc.strerror or exc}")
        return errors

    def _commit_backups(self) -> list[str]:
        """Remove saved originals after every output has been written successfully."""
        warnings: list[str] = []
        for directory in self._backup_dirs.values():
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError as exc:
                warnings.append(f"Could not remove saved originals from {directory.name}: {exc.strerror or exc}")
        self._backup_dirs.clear()
        self._backups.clear()
        self._managed_outputs.clear()
        return warnings

    # ------------------------------------------------------------------ the whole job
    def _execute(self) -> ItemResult:
        ctx, options, source = self.ctx, self.options, self.source
        cfg = FFmpegConfig.from_services(ctx.services)
        ctx.progress(0.0, "Reading video information")
        info = probe(source, cfg, control=ctx.control)
        ctx.progress(0.02, "Choosing frames")
        plan = plan_for(info, cfg, options, ctx.control)
        total = len(plan)
        ctx.log(f"{source.name}: {total} frame{'s' if total != 1 else ''} planned")
        self.file_decimals = clock_decimals(plan.times)
        kept: list[Path] = []  # outputs that existed already and were left alone ('skip' policy)

        reader = open_frame_source(source, cfg, info, control=ctx.control, fast_seek=bool(options["extract.fast_seek"]))
        try:
            display = _display_size(reader, info)
            max_pixels = int(ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
            if reader.backend == "opencv" and max_pixels and display[0] * display[1] > max_pixels:
                raise ToolError(
                    f"{source.name} is too large for the OpenCV frame reader",
                    hint="Install FFmpeg or raise 'advanced.limits.max_image_pixels' in Settings.",
                )
            composer = self._composer(info, plan, display) if options["sheet.generate"] else None
            if composer is not None and self.planner.overwrite == "skip":
                existing = self._existing_sheet(composer)
                if existing is not None:
                    kept.append(existing)
                    composer = None
                    self.notes.append("The contact sheet already exists and was kept.")
            save_frames = bool(options["frames.save"])
            if save_frames:
                self._plan_frames_folder(total, display)
                assert self.frames_target is not None  # noqa: S101
                if self.frames_target.skip:
                    kept.append(self.frames_target.path)
                    self.frames_target = None
                    self.frames_dir = None
                    save_frames = False
                    self.notes.append("The frames folder already exists and was kept.")
            if composer is None and not save_frames:
                return ItemResult(outputs=kept, skipped=True, message="Skipped: the output already exists")

            extracted = self._extract(reader, plan, composer, save_frames, display)
            if composer is not None:
                last = composer.finish()
                if last is not None:
                    self._write_page(last, composer)
                self.notes.extend(composer.notes)
        finally:
            reader.close()
        failed = total - extracted
        if failed:
            self.notes.append(f"{failed} of {total} frames could not be extracted.")
        ctx.progress(1.0, "Done")
        result = self._result(info, reader, plan, extracted, kept)
        warnings = self._commit_backups()
        if warnings:
            result.message += " \u00b7 " + " ".join(warnings)
        return result

    # ------------------------------------------------------------------ setup
    def _composer(self, info: MediaInfo, plan: FramePlan, display: tuple[int, int]) -> SheetComposer:
        style = style_from_options(self.options, plan.times)
        max_pixels = int(self.ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
        composer = SheetComposer(
            style,
            total=len(plan),
            display_size=display,
            header=header_for(info),
            max_pixels=max_pixels,
            max_side=FORMAT_MAX_SIDE.get(self.fmt.key, DEFAULT_MAX_SIDE),
            format_label=self.fmt.label,
        )
        template = with_page_suffix(str(self.options["output.naming_template"]), composer.layout.pages)
        self.sheet_planner = replace(self.planner, template=template)
        return composer

    def _existing_sheet(self, composer: SheetComposer) -> Path | None:
        """Under the 'skip' policy: the first sheet's file when it exists already, else ``None`` (nothing is left reserved)."""
        layout = composer.layout
        count = min(layout.per_page, composer.total)
        fields = sheet_fields(layout, 1, count, layout.page_size(layout.rows_for(count)), self.fmt.extension)
        target = self.sheet_planner.plan(self.source, self.fmt.extension, fields, base_dir=self.item.base_dir, index=self.index)
        if target.skip:
            return target.path
        target.discard()
        return None

    def _plan_frames_folder(self, total: int, display: tuple[int, int]) -> None:
        options = self.options
        fields = {"format": self.fmt.extension, "frames": total}
        target = self.planner.plan_dir(
            self.source, str(options["frames.folder_template"]), fields, base_dir=self.item.base_dir, index=self.index
        )
        self.frames_target, self.frames_dir = target, target.path
        self.frame_size = frames_size(display, str(options["frames.resolution"]))
        max_pixels = int(self.ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
        if max_pixels and self.frame_size[0] * self.frame_size[1] > max_pixels:
            raise ToolError(
                f"The selected frame resolution exceeds the {max_pixels:,}-pixel limit",
                hint="Choose a lower frame resolution or raise 'advanced.limits.max_image_pixels' in Settings.",
            )
        self.frame_planner = replace(
            self.planner,
            location="custom",
            directory=str(target.path),
            preserve_structure=False,
            template=with_frame_suffix(str(options["frames.file_template"])),
        )

    # ------------------------------------------------------------------ extraction
    def _extract(
        self,
        reader: FrameSource,
        plan: FramePlan,
        composer: SheetComposer | None,
        save_frames: bool,
        display: tuple[int, int],
    ) -> int:
        """Read every planned frame and hand it to the sheet and/or the frames folder. Returns how many were read."""
        ctx = self.ctx
        wanted = [size for size in (self.frame_size if save_frames else None, composer.request_size if composer else None) if size]
        request = max(wanted, key=lambda size: size[0] * size[1])
        total = len(plan)
        extracted = streak = 0
        for position, planned in enumerate(plan.frames, start=1):
            ctx.progress(0.05 + 0.9 * (position - 1) / total, f"Frame {position} of {total}")
            image = reader.frame_at(planned.time, request)
            if image is None:
                streak += 1
                if not extracted and streak >= GIVE_UP_AFTER and reader.last_error is not None:
                    raise reader.last_error  # nothing works at all: do not try the remaining frames
                continue
            streak = 0
            extracted += 1
            try:
                if save_frames:
                    self._save_frame(image, planned, position)
                if composer is not None:
                    page = composer.add(image, planned.time, planned.number)
                    if page is not None:
                        self._write_page(page, composer)
            finally:
                image.close()
        if not extracted:
            raise reader.last_error or ToolError(
                f"No frame could be read from {self.source.name}",
                hint="The file may be damaged or use a codec this FFmpeg cannot decode.",
            )
        return extracted

    def _save_frame(self, image: Image.Image, planned: PlannedFrame, position: int) -> None:
        assert self.frame_planner is not None  # noqa: S101
        picture = image if image.size == self.frame_size else image.resize(self.frame_size, _RESAMPLE)
        try:
            fields = {
                "n": position,
                "frame": planned.number if planned.number >= 0 else position,
                "timestamp": file_clock(planned.time, self.file_decimals),
                "format": self.fmt.extension,
            }
            with self.frame_planner.plan(self.source, self.fmt.extension, fields, index=self.index) as target:
                if target.skip:
                    return
                self._backup_existing(target.path)
                result = write_prepared(Prepared(self.fmt, picture), target.path, self.frame_settings, control=self.ctx.control)
            self.written.append(target.path)
            self.frame_bytes += result.output_size
            self.frames_saved += 1
        finally:
            if picture is not image:
                picture.close()

    def _write_page(self, page: SheetPage, composer: SheetComposer) -> None:
        try:
            size = page.image.size
            fields = sheet_fields(composer.layout, page.number, page.frames, size, self.fmt.extension)
            with self.sheet_planner.plan(self.source, self.fmt.extension, fields, base_dir=self.item.base_dir, index=self.index) as target:
                if target.skip:
                    self.notes.append(f"Sheet {page.number} already exists and was kept.")
                    return
                self._backup_existing(target.path)
                result = write_prepared(Prepared(self.fmt, page.image), target.path, self.sheet_settings, control=self.ctx.control)
            self.written.append(target.path)
            self.sheets.append(_SheetFile(target.path, size, page.frames, result.output_size))
        finally:
            page.image.close()

    # ------------------------------------------------------------------ result
    def _result(self, info: MediaInfo, reader: FrameSource, plan: FramePlan, extracted: int, kept: list[Path]) -> ItemResult:
        sheets = self.sheets
        parts: list[str] = []
        if sheets:
            width, height = sheets[0].size
            noun = "sheet" if len(sheets) == 1 else "sheets"
            size = human_size(sum(sheet.bytes for sheet in sheets))
            parts.append(f"{len(sheets)} {noun} ({extracted} frames, {width:,} \u00d7 {height:,} px, {size})")
        if self.frames_dir is not None:
            parts.append(f"{self.frames_saved} frames saved to {self.frames_dir.name}")
        message = " \u00b7 ".join(parts) or "Nothing was written"
        notes = [*plan.notes, *self.notes]
        if notes:
            message += " \u00b7 " + " ".join(notes)
        self.ctx.log(f"{self.source.name}: {message}")
        outputs = [sheet.path for sheet in sheets]
        if self.frames_dir is not None:
            outputs.append(self.frames_dir)
        outputs.extend(kept)
        try:
            input_size = self.source.stat().st_size
        except OSError:
            input_size = info.size
        first = sheets[0].size if sheets else self.frame_size
        return ItemResult(
            outputs=outputs,
            message=message,
            meta={
                "input_size": input_size,
                "output_size": sum(sheet.bytes for sheet in sheets) + self.frame_bytes,
                "input_format": self.source.suffix.lstrip(".").upper(),
                "output_format": self.fmt.label,
                "dimensions": f"{first[0]}x{first[1]}",
                "pages": len(sheets),
                "frames": extracted,
                "planned": len(plan),
                "backend": reader.backend,
                "duration": round(info.video_duration, 3),
                "frames_dir": str(self.frames_dir) if self.frames_dir is not None else "",
            },
        )
