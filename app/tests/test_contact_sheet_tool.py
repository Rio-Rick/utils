from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.core.control import JobControl
from app.core.errors import Cancelled, DependencyMissing, ToolError
from app.engines.ffmpeg_engine import FFmpegConfig, MediaInfo, StreamInfo
from app.engines.frames import FFmpegFrameSource, VideoPreview
from app.tests.media import color_at_second, make_clip, nearest_color
from app.tools.base import RunContext, WorkItem
from app.tools.video.contact_sheet import (
    ContactSheet,
    file_clock,
    frames_size,
    header_for,
    preview_size,
    sheet_fields,
    spec_from_options,
    style_from_options,
    with_frame_suffix,
    with_page_suffix,
)

ffmpeg = pytest.mark.ffmpeg

TIMES = {"extract.mode": "timestamps", "extract.timestamps": "0.5 1.5 2.5 3.5"}  # seconds 0..3: red, green, blue, yellow
PLAIN = {"format": "png", "header.enabled": False, "overlay.timestamp": False}  # exact pixels, nothing drawn on top


@pytest.fixture
def tool(services) -> ContactSheet:
    found = services.plugins.get("video.contact_sheet")
    assert isinstance(found, ContactSheet)
    return found


@pytest.fixture
def ff_services(services, media_tools):
    """The shared services, pointed at the FFmpeg binaries the tests found."""
    paths = {"paths.ffmpeg": media_tools.ffmpeg}
    if media_tools.ffprobe:
        paths["paths.ffprobe"] = media_tools.ffprobe
    services.config.set_many("advanced", paths, save=False)
    return services


@pytest.fixture
def movie(tmp_path: Path, sample_video: Path) -> Path:
    """A private copy of the sample clip, so outputs never land in the shared media directory."""
    target = tmp_path / "movie.mp4"
    shutil.copy(sample_video, target)
    return target


def run(tool: ContactSheet, services, source: Path, base: Path | None = None, *, ctx: RunContext | None = None, **overrides: Any):
    options = tool.resolve_options(services, overrides=overrides)
    return tool.run_item(WorkItem(source, base, extra={"index": 1}), options, ctx or RunContext(services))


def pixel(path: Path, x: int, y: int) -> tuple[int, int, int]:
    with Image.open(path) as image:
        return image.convert("RGB").getpixel((x, y))


# --------------------------------------------------------------------------- options (no FFmpeg needed)
def test_defaults_are_valid_and_cover_every_documented_group(tool, services):
    options = tool.validate_options({})
    assert options["extract.mode"] == "count" and options["extract.count"] == 9
    assert (options["grid.columns"], options["grid.rows"], options["thumb.width"]) == (3, 3, 640)
    assert options["format"] == "jpeg" and options["quality"] == 90
    assert {s.group for s in tool.options} >= {"Frames", "Result", "Grid", "Thumbnails", "Labels", "Layout", "Format", "Output"}
    assert tool.available_choices("format") == ("png", "jpeg", "webp")
    assert tool.available_choices("quality") is None
    assert "contact_sheet" in services.config.domains()
    assert tool.requires == ("ffmpeg|opencv",)
    assert {"mp4", "mkv", "webm"} <= tool.supported_extensions()


def test_sheets_have_their_own_output_defaults_but_still_follow_the_shared_location(tool, services):
    services.config.set("processing", "output.subfolder_name", "elsewhere", save=False)
    services.config.set("processing", "output.location", "same", save=False)
    options = tool.resolve_options(services)
    assert options["output.subfolder_name"] == "contact_sheets"
    assert options["output.naming_template"] == "{name}_sheet"
    assert options["output.location"] == "same"


def test_user_settings_in_the_contact_sheet_file_become_the_defaults(tool, services):
    services.config.set_many("contact_sheet", {"grid.columns": 10, "extract.count": 100, "extract.max_frames": 500}, save=False)
    options = tool.resolve_options(services)
    assert (options["grid.columns"], options["extract.count"]) == (10, 100)
    assert tool.resolve_options(services, overrides={"grid.columns": 3})["grid.columns"] == 3


def test_contact_sheet_defaults_use_a_readable_three_by_three_layout(tool, services):
    options = tool.resolve_options(services)
    style = style_from_options(options)
    assert (options["extract.count"], options["extract.auto_target"]) == (9, 9)
    assert (style.columns, style.rows, style.thumb_width) == (3, 3, 640)


def test_a_numeric_choice_survives_being_written_without_quotes(tool):
    assert tool.validate_options({"frames.resolution": 720})["frames.resolution"] == "720"


def test_options_are_translated_for_the_engines(tool):
    options = tool.validate_options({
        "extract.mode": "seconds", "extract.interval_seconds": 2.5, "range.start": "1:00", "range.end": "2:30",
        "grid.columns": 4, "grid.rows": 3, "thumb.width": 200, "thumb.height": 100, "thumb.fit": "fill",
        "overlay.frame_number": True, "overlay.time_decimals": "2", "font.size": 20, "border.width": 2, "layout.spacing": 3,
    })
    spec = spec_from_options(options)
    assert (spec.mode, spec.interval_seconds, spec.start, spec.end) == ("seconds", 2.5, 60.0, 150.0)
    style = style_from_options(options)
    assert (style.columns, style.rows, style.thumb_width, style.thumb_height, style.fit) == (4, 3, 200, 100, "fill")
    assert (style.frame_number, style.time_decimals, style.font_size, style.border_width, style.spacing) == (True, 2, 20, 2, 3)
    assert spec_from_options(tool.validate_options({})).end == 0  # empty = to the end of the video


def test_an_automatic_precision_follows_the_frame_spacing(tool):
    options = tool.validate_options({})
    assert style_from_options(options, [0.0, 10.0, 20.0]).time_decimals == 0
    assert style_from_options(options, [0.0, 0.5, 1.0]).time_decimals == 1
    assert style_from_options(options, [0.0, 0.04, 0.08]).time_decimals == 3


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"sheet.generate": False, "frames.save": False}, "Nothing to create"),
        ({"extract.mode": "timestamps"}, "No timestamps"),
        ({"extract.timestamps": "1:30, abc"}, "Invalid settings"),
        ({"range.start": "soon"}, "Invalid settings"),
        ({"range.start": "2:00", "range.end": "1:00"}, "end time must be after"),
        ({"output.naming_template": "{name}_{nope}"}, "Unknown naming template field"),
        ({"frames.save": True, "frames.file_template": "{bad}"}, "Unknown naming template field"),
        ({"frames.save": True, "frames.folder_template": "{n}"}, "Unknown naming template field"),
        ({"thumb.width": 5}, "Invalid settings"),
        ({"grid.columns": 500}, "Invalid settings"),
        ({"layout.background": "red"}, "Invalid settings"),
        ({"extract.interval_seconds": 0.0, "extract.mode": "seconds"}, "Invalid settings"),
    ],
)
def test_invalid_combinations_are_rejected_before_any_work(tool, overrides, message):
    with pytest.raises(ToolError, match=message):
        tool.validate_options(overrides)


def test_a_template_is_only_checked_when_its_output_is_wanted(tool):
    options = tool.validate_options({"sheet.generate": False, "frames.save": True, "output.naming_template": "{nope}"})
    assert options["frames.save"] is True
    tool.validate_options({"frames.save": False, "frames.file_template": "{bad}"})


def test_names_are_made_unique_when_the_template_cannot_do_it():
    assert with_page_suffix("{name}_sheet", 1) == "{name}_sheet"
    assert with_page_suffix("{name}_sheet", 3) == "{name}_sheet_{page:02d}"
    assert with_page_suffix("{name}_p{page}", 3) == "{name}_p{page}"
    assert with_frame_suffix("{name}_frame") == "{name}_frame_{n:04d}"
    assert with_frame_suffix("{name}_{timestamp}") == "{name}_{timestamp}"
    assert with_frame_suffix("f{frame}") == "f{frame}"


def test_helpers_for_times_sizes_and_fields():
    assert file_clock(83.5, 0) == "00-01-23" and file_clock(83.5, 1) == "00-01-23.5" and file_clock(3725, 0) == "01-02-05"
    assert frames_size((1920, 1080), "720") == (1280, 720)
    assert frames_size((640, 360), "1080") == (640, 360)  # never enlarged
    assert frames_size((1920, 1080), "original") == (1920, 1080)
    assert frames_size((1080, 1920), "480") == (270, 480)
    assert preview_size((1920, 1080)) == (240, 135) and preview_size((1080, 1920)) == (135, 240) and preview_size((100, 50)) == (100, 50)


def test_sheet_fields_describe_one_page():
    from app.engines.contact_sheet import SheetComposer, SheetStyle

    composer = SheetComposer(SheetStyle(columns=2, rows=2, thumb_width=40, header=False), total=5, display_size=(80, 40))
    first = sheet_fields(composer.layout, 1, 4, (100, 80), "png")
    last = sheet_fields(composer.layout, 2, 1, (100, 40), "png")
    assert first == {"page": 1, "pages": 2, "format": "png", "columns": 2, "rows": 2, "width": 100, "height": 80, "frames": 4}
    assert last["rows"] == 1 and last["frames"] == 1 and last["page"] == 2


def test_the_header_lists_the_facts_of_the_video():
    video = StreamInfo(0, "video", codec="h264", profile="High", width=1920, height=1080, fps=29.97, bit_rate=1_800_000)
    audio = StreamInfo(1, "audio", codec="aac", profile="LC", channels=2, channel_layout="stereo", sample_rate=48000, bit_rate=128_000)
    info = MediaInfo(Path("/media/clip.mp4"), duration=3725.0, size=1_500_000, bit_rate=2_000_000, streams=(video, audio))
    header = header_for(info)
    assert header.title == "clip.mp4"
    assert "Duration: 01:02:05" in header.details
    assert "Resolution: 1920\u00d71080" in header.details
    assert "Frame rate: 29.97 fps" in header.details
    assert any(line.startswith("Video: H264 (High), ") for line in header.details)
    assert any(line.startswith("Audio: AAC (LC), stereo, 48 kHz") for line in header.details)
    assert any(line.startswith("Size: 1.4") or line.startswith("Size: 1.5") for line in header.details)


def test_a_dropped_folder_does_not_pick_up_the_tools_own_output_folder(tool, services, tmp_path):
    (tmp_path / "contact_sheets").mkdir()
    (tmp_path / "a.mp4").write_bytes(b"x")
    (tmp_path / "contact_sheets" / "old.mp4").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("no video")
    scan = tool.expand_inputs([tmp_path], tool.resolve_options(services))
    assert [path.name for path in scan.paths] == ["a.mp4"]


# --------------------------------------------------------------------------- real FFmpeg
@ffmpeg
def test_a_sheet_places_the_right_frames_in_the_right_cells(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"grid.columns": 2, "thumb.width": 64, "layout.padding": 10, "layout.spacing": 4})
    out = movie.parent / "contact_sheets" / "movie_sheet.png"
    assert result.outputs == [out] and not result.skipped
    with Image.open(out) as image:
        assert image.size == (2 * 10 + 2 * 64 + 4, 2 * 10 + 2 * 36 + 4)
    assert pixel(out, 1, 1) == (32, 33, 36)  # the sheet background, #202124
    for number in range(4):
        column, row = number % 2, number // 2
        centre = (10 + column * (64 + 4) + 32, 10 + row * (36 + 4) + 18)
        assert nearest_color(pixel(out, *centre)) == color_at_second(number), f"cell {number}"
    assert result.meta["pages"] == 1 and result.meta["frames"] == 4 and result.meta["planned"] == 4
    assert result.meta["dimensions"] == "152x96" and result.meta["output_format"] == "PNG" and result.meta["input_format"] == "MP4"
    assert result.meta["input_size"] == movie.stat().st_size and result.meta["output_size"] == out.stat().st_size
    assert result.meta["backend"] == "ffmpeg" and result.meta["duration"] == pytest.approx(10.0, abs=0.1)
    assert result.message.startswith("1 sheet (4 frames, 152 \u00d7 96 px, ")
    assert movie.exists()


@ffmpeg
def test_the_default_run_makes_a_labelled_jpeg_sheet_with_a_header(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **{"extract.count": 6, "grid.columns": 3})
    out = result.outputs[0]
    assert out == movie.parent / "contact_sheets" / "movie_sheet.jpg"
    with Image.open(out) as image:
        assert image.format == "JPEG"
        width, height = image.size
    # 3 columns of 640 px, padding 16, spacing 8 -> 1968 wide.
    assert width == 2 * 16 + 3 * 640 + 2 * 8
    assert height > 2 * 16 + 2 * 180 + 8
    assert result.meta["frames"] == 6


@ffmpeg
def test_readable_contact_sheet_preset_keeps_larger_png_thumbnails(tool, ff_services, movie):
    preset = ff_services.presets.get("builtin.contact-sheet.readable-3x3")
    assert preset is not None
    options = tool.resolve_options(ff_services, preset=preset.options)
    result = tool.run_item(WorkItem(movie, extra={"index": 1}), options, RunContext(ff_services))

    assert len(result.outputs) == 1
    assert result.meta["frames"] == 9
    with Image.open(result.outputs[0]) as image:
        assert image.format == "PNG"
        assert image.width == 2 * 16 + 3 * 960 + 2 * 8


@ffmpeg
def test_rows_per_sheet_split_the_frames_over_several_sheets(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **{"extract.timestamps": "0.5 1.5 2.5 3.5 4.5"}, **{"extract.mode": "timestamps"},
                 **PLAIN, **{"grid.columns": 2, "grid.rows": 2, "thumb.width": 64})
    folder = movie.parent / "contact_sheets"
    assert result.outputs == [folder / "movie_sheet_01.png", folder / "movie_sheet_02.png"]
    sizes = [Image.open(path).size for path in result.outputs]
    assert sizes[0][1] > sizes[1][1] and sizes[0][0] == sizes[1][0]  # the last sheet only has one row
    assert nearest_color(pixel(result.outputs[1], 16 + 32, 16 + 18)) == color_at_second(4)
    assert result.meta["pages"] == 2 and result.meta["frames"] == 5 and result.message.startswith("2 sheets (5 frames")


@ffmpeg
def test_a_template_with_page_fields_names_every_sheet(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **{"extract.timestamps": "0.5 1.5 2.5 3.5 4.5", "extract.mode": "timestamps"}, **PLAIN,
                 **{"grid.columns": 2, "grid.rows": 2, "thumb.width": 64, "output.naming_template": "{name}_p{page}of{pages}_{columns}x{rows}_{format}"})
    assert [path.name for path in result.outputs] == ["movie_p1of2_2x2_png.png", "movie_p2of2_2x1_png.png"]


@ffmpeg
def test_frames_can_be_saved_without_a_sheet(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **{"extract.mode": "timestamps", "extract.timestamps": "0.5 2.5 4.5"},
                 **{"sheet.generate": False, "frames.save": True, "format": "png"})
    folder = movie.parent / "contact_sheets" / "movie_frames"
    assert result.outputs == [folder] and result.meta["frames_dir"] == str(folder) and result.meta["pages"] == 0
    names = sorted(path.name for path in folder.iterdir())
    assert names == ["movie_0001_00-00-00.png", "movie_0002_00-00-02.png", "movie_0003_00-00-04.png"]
    for name, second in zip(names, (0, 2, 4), strict=True):
        with Image.open(folder / name) as image:
            assert image.size == (320, 180)
        assert nearest_color(pixel(folder / name, 160, 90)) == color_at_second(second)
    assert result.message == "3 frames saved to movie_frames"
    assert not (movie.parent / "contact_sheets" / "movie_sheet.png").exists()


@ffmpeg
def test_frames_and_sheet_together_with_a_smaller_frame_resolution(tool, ff_services, media_tools, tmp_path):
    big = make_clip(media_tools, tmp_path / "big.mp4", seconds=5, size=(640, 360), audio_seconds=None)
    result = run(tool, ff_services, big, **TIMES, **PLAIN, **{"frames.save": True, "frames.resolution": "240", "grid.columns": 2,
                 "frames.file_template": "{name}_shot{n}", "frames.folder_template": "{name}_{format}_{frames}"})
    folder = tmp_path / "contact_sheets"
    sheet, frames = folder / "big_sheet.png", folder / "big_png_4"
    assert result.outputs == [sheet, frames]
    assert sorted(path.name for path in frames.iterdir()) == [f"big_shot{n}.png" for n in range(1, 5)]
    with Image.open(frames / "big_shot1.png") as image:
        assert image.size == (427, 240)
    assert nearest_color(pixel(frames / "big_shot3.png", 200, 120)) == color_at_second(2)
    with Image.open(sheet) as image:
        assert image.size == (2 * 16 + 2 * 640 + 8, 2 * 16 + 2 * 360 + 8)  # sheet resolution is independent of saved-frame resolution
    assert nearest_color(pixel(sheet, 16 + 160, 16 + 90)) == color_at_second(0)
    assert result.message.count("\u00b7") == 1 and "4 frames saved to big_png_4" in result.message
    assert result.meta["output_size"] > sheet.stat().st_size


@ffmpeg
def test_a_frame_template_without_a_varying_field_still_gives_distinct_files(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **TIMES, **{"sheet.generate": False, "frames.save": True, "format": "png",
                 "frames.file_template": "shot", "output.overwrite": "overwrite"})
    assert sorted(path.name for path in result.outputs[0].iterdir()) == [f"shot_{n:04d}.png" for n in range(1, 5)]


@ffmpeg
def test_keyframes_mode_uses_the_videos_keyframes(tool, ff_services, movie, media_tools):
    if not media_tools.ffprobe:
        pytest.skip("keyframes need ffprobe")
    result = run(tool, ff_services, movie, **PLAIN, **{"extract.mode": "keyframes", "grid.columns": 5, "thumb.width": 32})
    assert result.meta["frames"] == 5  # keyframes at 0, 2, 4, 6 and 8 s
    for number, second in enumerate((0, 2, 4, 6, 8)):
        assert nearest_color(pixel(result.outputs[0], 16 + number * (32 + 8) + 16, 16 + 9)) == color_at_second(second)


@ffmpeg
def test_start_and_end_limit_the_part_of_the_video_that_is_used(tool, ff_services, movie):
    result = run(tool, ff_services, movie, **PLAIN, **{"extract.mode": "seconds", "extract.interval_seconds": 1.0, "range.start": "2",
                 "range.end": "0:05", "grid.columns": 3, "thumb.width": 32})
    assert result.meta["frames"] == 3  # 2, 3 and 4 s
    first = pixel(result.outputs[0], 16 + 16, 16 + 9)
    assert nearest_color(first) == color_at_second(2)


@ffmpeg
def test_portrait_and_anamorphic_videos_keep_their_displayed_shape(tool, ff_services, rotated_video, anamorphic_video, tmp_path):
    portrait = tmp_path / "phone.mp4"
    shutil.copy(rotated_video, portrait)
    wide = tmp_path / "wide.mp4"
    shutil.copy(anamorphic_video, wide)
    common = {**PLAIN, "extract.mode": "timestamps", "extract.timestamps": "0.5", "grid.columns": 1, "layout.padding": 0}
    shown = run(tool, ff_services, portrait, **common, **{"thumb.width": 90})
    assert Image.open(shown.outputs[0]).size == (90, 160)  # stored 320x180 but shown 180x320
    assert nearest_color(pixel(shown.outputs[0], 45, 80)) == color_at_second(0)
    stretched = run(tool, ff_services, wide, **common, **{"thumb.width": 160})
    assert Image.open(stretched.outputs[0]).size == (160, 45)  # 2:1 pixel aspect ratio: shown 640x180


@ffmpeg
def test_naming_follows_the_folder_structure_and_the_item_index(tool, ff_services, tmp_path, sample_video):
    (tmp_path / "trip" / "day1").mkdir(parents=True)
    video = tmp_path / "trip" / "day1" / "clip.mp4"
    shutil.copy(sample_video, video)
    options = tool.resolve_options(ff_services, overrides={**TIMES, **PLAIN, "output.naming_template": "{index:02d}_{parent}_{name}"})
    result = tool.run_item(WorkItem(video, tmp_path / "trip", extra={"index": 7}), options, RunContext(ff_services))
    assert result.outputs == [tmp_path / "trip" / "contact_sheets" / "day1" / "07_day1_clip.png"]


@ffmpeg
def test_existing_sheets_are_numbered_replaced_or_skipped_according_to_the_policy(tool, ff_services, movie):
    folder = movie.parent / "contact_sheets"
    first = run(tool, ff_services, movie, **TIMES, **PLAIN)
    second = run(tool, ff_services, movie, **TIMES, **PLAIN)
    assert [p.name for p in first.outputs] == ["movie_sheet.png"] and [p.name for p in second.outputs] == ["movie_sheet (1).png"]

    before = (folder / "movie_sheet.png").stat().st_mtime_ns
    replaced = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"output.overwrite": "overwrite"})
    assert replaced.outputs == [folder / "movie_sheet.png"] and (folder / "movie_sheet.png").stat().st_mtime_ns >= before
    assert sorted(p.name for p in folder.iterdir()) == ["movie_sheet (1).png", "movie_sheet.png"]

    skipped = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"output.overwrite": "skip"})
    assert skipped.skipped and skipped.outputs == [folder / "movie_sheet.png"] and skipped.message.startswith("Skipped")
    assert sorted(p.name for p in folder.iterdir()) == ["movie_sheet (1).png", "movie_sheet.png"]


@ffmpeg
def test_skip_leaves_the_existing_sheet_alone_but_still_saves_missing_frames(tool, ff_services, movie):
    folder = movie.parent / "contact_sheets"
    run(tool, ff_services, movie, **TIMES, **PLAIN)
    stamp = (folder / "movie_sheet.png").stat().st_mtime_ns
    result = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"output.overwrite": "skip", "frames.save": True})
    assert not result.skipped and (folder / "movie_sheet.png").stat().st_mtime_ns == stamp
    assert (folder / "movie_frames").is_dir() and len(list((folder / "movie_frames").iterdir())) == 4
    assert "contact sheet already exists" in result.message
    again = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"output.overwrite": "skip", "frames.save": True})
    assert again.skipped and {p.name for p in again.outputs} == {"movie_sheet.png", "movie_frames"}


@ffmpeg
def test_cancelling_removes_everything_that_was_written(tool, ff_services, movie):
    control = JobControl()

    def cancel_late(fraction: float, message: str) -> None:
        if message == "Frame 6 of 8":  # the first sheet is written and frames are on disk by now
            control.cancel()

    ctx = RunContext(ff_services, control=control, on_progress=cancel_late)
    with pytest.raises(Cancelled):
        run(tool, ff_services, movie, ctx=ctx, **PLAIN, **{"extract.mode": "timestamps", "extract.timestamps": "0.5 1.5 2.5 3.5 4.5 5.5 6.5 7.5",
            "grid.columns": 2, "grid.rows": 2, "thumb.width": 64, "frames.save": True})
    assert list((movie.parent / "contact_sheets").rglob("*")) == []
    assert not list(movie.parent.glob("**/*.part*"))


@ffmpeg
def test_cancelling_overwrite_restores_every_previous_output(tool, ff_services, movie):
    settings = {
        "extract.mode": "timestamps",
        "extract.timestamps": "0.5 1.5 2.5 3.5 4.5 5.5 6.5 7.5",
        "grid.columns": 2,
        "grid.rows": 2,
        "thumb.width": 64,
        "frames.save": True,
        "output.overwrite": "overwrite",
    }
    output_root = movie.parent / "contact_sheets"
    run(tool, ff_services, movie, **PLAIN, **settings)
    before = {
        path.relative_to(output_root): path.read_bytes()
        for path in output_root.rglob("*")
        if path.is_file()
    }
    control = JobControl()

    def cancel_late(_fraction: float, message: str) -> None:
        if message == "Frame 6 of 8":
            control.cancel()

    ctx = RunContext(ff_services, control=control, on_progress=cancel_late)
    with pytest.raises(Cancelled):
        run(tool, ff_services, movie, ctx=ctx, **PLAIN, **settings)

    after = {
        path.relative_to(output_root): path.read_bytes()
        for path in output_root.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert not list(output_root.rglob(".lmt-backup-*"))


@ffmpeg
def test_progress_counts_frames_and_ends_at_one(tool, ff_services, movie):
    seen: list[tuple[float, str]] = []
    lines: list[str] = []
    ctx = RunContext(ff_services, on_progress=lambda f, m: seen.append((f, m)), on_log=lines.append)
    run(tool, ff_services, movie, ctx=ctx, **TIMES, **PLAIN)
    messages = [m for _f, m in seen]
    assert [f"Frame {n} of 4" for n in range(1, 5)] == [m for m in messages if m.startswith("Frame")]
    fractions = [f for f, _m in seen]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0
    assert lines and lines[-1].startswith("movie.mp4: 1 sheet")


@ffmpeg
def test_files_that_are_not_usable_videos_fail_with_a_clear_error_and_leave_no_output(tool, ff_services, tmp_path, corrupt_video, audio_only_file):
    bad = tmp_path / "bad.mp4"
    shutil.copy(corrupt_video, bad)
    with pytest.raises(ToolError):
        run(tool, ff_services, bad, **TIMES)
    tone = tmp_path / "tone.wav"
    shutil.copy(audio_only_file, tone)
    with pytest.raises(ToolError, match="no video stream"):
        run(tool, ff_services, tone, **TIMES)
    with pytest.raises(ToolError, match="was not found"):
        run(tool, ff_services, tmp_path / "missing.mp4", **TIMES)
    assert list(tmp_path.rglob("contact_sheets")) == [] or list((tmp_path / "contact_sheets").rglob("*")) == []


@ffmpeg
def test_a_canvas_that_is_too_large_is_refused_before_any_frame_is_read(tool, ff_services, movie):
    nine = {"extract.mode": "timestamps", "extract.timestamps": " ".join(f"{n}.5" for n in range(9))}
    with pytest.raises(ToolError, match="cannot store") as excinfo:
        run(tool, ff_services, movie, **nine, **{"format": "webp", "grid.columns": 1, "thumb.width": 8000, "thumb.height": 8000})
    assert "Rows per sheet" in excinfo.value.hint
    assert not (movie.parent / "contact_sheets").exists() or list((movie.parent / "contact_sheets").rglob("*")) == []


@ffmpeg
def test_frames_that_cannot_be_read_are_reported_but_do_not_stop_the_sheet(tool, ff_services, movie, monkeypatch):
    original = FFmpegFrameSource.frame_at

    def flaky(self, seconds, size=None):
        return None if abs(seconds - 1.5) < 1e-6 else original(self, seconds, size)

    monkeypatch.setattr(FFmpegFrameSource, "frame_at", flaky)
    result = run(tool, ff_services, movie, **TIMES, **PLAIN, **{"grid.columns": 2, "thumb.width": 64})
    assert result.meta["frames"] == 3 and result.meta["planned"] == 4
    assert "1 of 4 frames could not be extracted" in result.message


@ffmpeg
def test_a_video_where_nothing_can_be_read_gives_up_early(tool, ff_services, movie, monkeypatch):
    calls: list[float] = []

    def broken(self, seconds, size=None):
        calls.append(seconds)
        self.last_error = ToolError("The decoder failed")
        return None

    monkeypatch.setattr(FFmpegFrameSource, "frame_at", broken)
    with pytest.raises(ToolError, match="decoder failed"):
        run(tool, ff_services, movie, **PLAIN, **{"extract.mode": "timestamps", "extract.timestamps": " ".join(f"{n}.5" for n in range(9))})
    assert len(calls) == 5
    assert not (movie.parent / "contact_sheets").exists() or list((movie.parent / "contact_sheets").rglob("*")) == []

    calls.clear()
    monkeypatch.setattr(FFmpegFrameSource, "frame_at", lambda self, seconds, size=None: None)
    with pytest.raises(ToolError, match="No frame could be read"):
        run(tool, ff_services, movie, **TIMES, **PLAIN)


# --------------------------------------------------------------------------- without FFmpeg
def _without_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FFmpegConfig, "from_services", classmethod(lambda cls, services: FFmpegConfig()))


@ffmpeg
def test_opencv_is_used_when_ffmpeg_is_not_installed(tool, services, movie, monkeypatch):
    pytest.importorskip("cv2")
    _without_ffmpeg(monkeypatch)
    result = run(tool, services, movie, **TIMES, **PLAIN, **{"grid.columns": 2, "thumb.width": 64, "layout.padding": 10, "layout.spacing": 4})
    assert result.meta["backend"] == "opencv" and result.meta["frames"] == 4
    out = result.outputs[0]
    for number in range(4):
        centre = (10 + (number % 2) * 68 + 32, 10 + (number // 2) * 40 + 18)
        assert nearest_color(pixel(out, *centre)) == color_at_second(number)
    with pytest.raises(DependencyMissing, match="FFprobe"):
        run(tool, services, movie, **PLAIN, **{"extract.mode": "keyframes"})


@ffmpeg
def test_without_ffmpeg_and_opencv_the_error_explains_how_to_install(tool, services, movie, monkeypatch):
    _without_ffmpeg(monkeypatch)
    monkeypatch.setitem(sys.modules, "cv2", None)  # makes `import cv2` fail
    with pytest.raises(DependencyMissing) as excinfo:
        run(tool, services, movie, **TIMES)
    assert "FFmpeg" in excinfo.value.message and excinfo.value.hint


# --------------------------------------------------------------------------- preview
@ffmpeg
def test_the_preview_shows_the_facts_and_a_few_frames_spread_over_the_plan(tool, ff_services, movie):
    options = tool.resolve_options(ff_services, overrides={"extract.count": 25})
    preview = tool.make_preview(movie, options, ff_services, JobControl())
    assert isinstance(preview, VideoPreview)
    assert preview.total == 25 and len(preview.frames) == 6
    assert preview.info.video.width == 320 and preview.info.video_duration == pytest.approx(10.0, abs=0.1)
    times = [seconds for seconds, _image in preview.frames]
    assert times == sorted(times) and times[0] < 1 and times[-1] > 9
    assert all(image.size == (240, 135) for _t, image in preview.frames)
    assert nearest_color(preview.frames[0][1].getpixel((120, 67))) == color_at_second(times[0])
    assert nearest_color(preview.frames[-1][1].getpixel((120, 67))) == color_at_second(times[-1])


@ffmpeg
def test_the_preview_explains_why_there_is_nothing_to_show(tool, ff_services, movie, audio_only_file):
    options = tool.resolve_options(ff_services, overrides={"range.start": "1:00"})
    preview = tool.make_preview(movie, options, ff_services, JobControl())
    assert preview.frames == () and preview.total == 0 and "start time" in preview.notes[0]
    assert preview.info.video is not None  # the facts are still there

    tone = tool.make_preview(audio_only_file, tool.resolve_options(ff_services), ff_services, JobControl())
    assert tone.frames == () and "no video" in tone.notes[0]


@ffmpeg
def test_a_preview_can_be_cancelled(tool, ff_services, movie):
    control = JobControl()
    control.cancel()
    with pytest.raises(Cancelled):
        tool.make_preview(movie, tool.resolve_options(ff_services), ff_services, control)
