from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.control import JobControl
from app.core.errors import ProcessError, ToolError
from app.core.formatting import human_size
from app.core.naming import OutputPlanner
from app.engines.ffmpeg_engine import FFmpegConfig, MediaInfo, StreamInfo, probe
from app.engines.media_conversion import (
    convert_to_target,
    parse_seconds,
    progress_duration,
)
from app.engines.process import path_arg
from app.tools.audio.converter import AudioConverter
from app.tools.base import RunContext, WorkItem
from app.tools.video import converter as video_converter_module
from app.tools.video import merger as video_merger_module
from app.tools.video.converter import VideoConverter
from app.tools.video.merger import VideoMerger


@pytest.fixture
def ff_services(services, media_tools):
    paths = {"paths.ffmpeg": media_tools.ffmpeg}
    if media_tools.ffprobe:
        paths["paths.ffprobe"] = media_tools.ffprobe
    services.config.set_many("advanced", paths, save=False)
    return services


@pytest.fixture
def video_tool(services) -> VideoConverter:
    tool = services.plugins.get("video.converter")
    assert isinstance(tool, VideoConverter)
    return tool


@pytest.fixture
def audio_tool(services) -> AudioConverter:
    tool = services.plugins.get("audio.converter")
    assert isinstance(tool, AudioConverter)
    return tool


@pytest.fixture
def video_merger(services) -> VideoMerger:
    tool = services.plugins.get("video.merger")
    assert isinstance(tool, VideoMerger)
    return tool


def _output_options(directory: Path) -> dict[str, object]:
    return {
        "output.location": "custom",
        "output.directory": str(directory),
        "output.naming_template": "{name}_converted",
    }


def test_video_tool_defaults_and_validation(video_tool: VideoConverter) -> None:
    defaults = video_tool.validate_options({})
    assert defaults["format"] == "mp4"
    assert defaults["preset"] == "balanced"
    assert {"mp4", "mkv", "avi", "mov", "webm", "gif"} <= set(video_tool.option_map()["format"].choices)
    with pytest.raises(ToolError, match="Stream copy cannot resize"):
        video_tool.validate_options({"preset": "original", "resolution": "720"})
    with pytest.raises(ToolError, match="WebM supports"):
        video_tool.validate_options({"format": "webm", "video.codec": "h264"})


def test_audio_tool_accepts_video_as_an_extraction_source(audio_tool: AudioConverter) -> None:
    assert "mp4" in audio_tool.supported_extensions()
    assert "wav" in audio_tool.supported_extensions()
    options = audio_tool.validate_options({"format": "wav", "normalize": True, "channels": "mono"})
    assert (options["format"], options["normalize"], options["channels"]) == ("wav", True, "mono")


def test_video_merger_rejects_incompatible_codec_and_quality_settings(video_merger: VideoMerger) -> None:
    with pytest.raises(ToolError, match="WebM supports"):
        video_merger.validate_options({"format": "webm", "video.codec": "h264"})
    with pytest.raises(ToolError, match="only supported by WebM"):
        video_merger.validate_options({"format": "mp4", "video.codec": "vp9"})
    with pytest.raises(ToolError, match="between 0 and 51"):
        video_merger.validate_options({"preset": "custom", "video.codec": "auto", "video.crf": 55})


def test_video_tools_map_the_selected_global_stream_index(services, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "with-cover.mp4"
    source.write_bytes(b"source")
    cover = StreamInfo(index=0, kind="video", codec="mjpeg", width=32, height=32, attached_pic=True)
    video = StreamInfo(index=1, kind="video", codec="h264", width=320, height=180, fps=25, duration=2)
    info = MediaInfo(source, duration=2, streams=(cover, video))
    command_args: list[list[str]] = []

    fake_config = SimpleNamespace(
        command=lambda: ["ffmpeg"],
        decode_args=lambda: [],
        output_args=(),
        threads=0,
    )
    config_factory = SimpleNamespace(from_services=lambda _services: fake_config)

    def fake_convert(_config, target, make_command, **_kwargs):
        command_args.append(make_command(target.path))
        target.path.write_bytes(b"converted")
        return target.path

    monkeypatch.setattr(video_converter_module, "FFmpegConfig", config_factory)
    monkeypatch.setattr(video_converter_module, "probe", lambda *_args, **_kwargs: info)
    monkeypatch.setattr(video_converter_module, "convert_to_target", fake_convert)
    converter = services.plugins.get("video.converter")
    assert converter is not None
    converter_options = converter.resolve_options(
        services,
        overrides={**_output_options(tmp_path / "converted"), "audio.codec": "none"},
    )
    converter.run_item(WorkItem(source), converter_options, RunContext(services))
    assert "0:1?" in command_args[-1]

    monkeypatch.setattr(video_merger_module, "FFmpegConfig", config_factory)
    monkeypatch.setattr(video_merger_module, "probe", lambda *_args, **_kwargs: info)
    monkeypatch.setattr(video_merger_module, "convert_to_target", fake_convert)
    merger = services.plugins.get("video.merger")
    assert merger is not None
    merger_options = merger.resolve_options(
        services,
        overrides={
            **_output_options(tmp_path / "merged"),
            "audio.mode": "video_only",
        },
    )
    merger.run_item(
        WorkItem(source, extra={"index": 1, "sources": [str(source), str(source)]}),
        merger_options,
        RunContext(services),
    )
    graph = command_args[-1][command_args[-1].index("-filter_complex") + 1]
    assert "[0:1]" in graph and "[1:1]" in graph


def test_ffmpeg_output_is_published_atomically_and_partial_files_are_removed(tmp_path: Path) -> None:
    source = tmp_path / "input.mp4"
    source.write_bytes(b"input")
    planner = OutputPlanner(location="same", overwrite="rename")
    target = planner.plan(source, "mp4")
    with pytest.raises(ProcessError, match="was not found"):
        with target:
            convert_to_target(
                FFmpegConfig(ffmpeg="/lmt-no-such-ffmpeg"),
                target,
                lambda output: ["/lmt-no-such-ffmpeg", path_arg(output)],
                duration=1,
                control=JobControl(),
                progress=lambda *_: None,
                log=lambda _: None,
            )
    assert not target.path.exists()
    assert not list(tmp_path.glob("*.partial.mp4"))
    assert not list(tmp_path.glob(".*.partial.mp4"))


def test_duration_helpers_reject_invalid_values_and_clamp_segments() -> None:
    assert progress_duration(10, 2, 7) == 5
    assert progress_duration(10, 8, 0) == 2
    assert parse_seconds("1.5", "Start") == 1.5
    with pytest.raises(ToolError, match="finite"):
        parse_seconds(float("nan"), "Start")


@pytest.mark.ffmpeg
def test_video_conversion_trims_resizes_and_removes_audio(
    video_tool: VideoConverter,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
    media_tools,
) -> None:
    options = video_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "video-out"),
            "preset": "custom",
            "video.codec": "h264",
            "video.crf": 28,
            "format": "mp4",
            "resolution": "custom",
            "custom.width": 160,
            "custom.height": 90,
            "trim.start": 1.0,
            "trim.end": 3.0,
            "audio.codec": "none",
        },
    )
    progress: list[float] = []
    result = video_tool.run_item(
        WorkItem(sample_video, extra={"index": 1}),
        options,
        RunContext(ff_services, on_progress=lambda value, _message: progress.append(value)),
    )
    output = result.primary_output
    assert output is not None and output.is_file()
    info = probe(output, FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe))
    assert info.video is not None
    assert info.video.display_size == (160, 90)
    assert not info.audio_streams
    assert info.duration == pytest.approx(2, abs=0.15)
    assert progress and progress[-1] == 1
    assert result.meta["size"] == output.stat().st_size
    assert result.message.endswith(human_size(output.stat().st_size))


@pytest.mark.ffmpeg
def test_video_converter_rounds_odd_custom_dimensions_for_common_codecs(
    video_tool: VideoConverter,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
    media_tools,
) -> None:
    options = video_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "odd-dimensions"),
            "preset": "custom",
            "video.codec": "h264",
            "format": "mp4",
            "resolution": "custom",
            "custom.width": 101,
            "custom.height": 99,
            "audio.codec": "none",
        },
    )
    result = video_tool.run_item(WorkItem(sample_video), options, RunContext(ff_services))
    output = result.primary_output
    assert output is not None and output.is_file()
    info = probe(output, FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe))
    assert info.video is not None
    width, height = info.video.display_size
    assert width <= 101 and height <= 99
    assert width % 2 == height % 2 == 0


@pytest.mark.ffmpeg
def test_video_converter_can_write_a_trimmed_gif(
    video_tool: VideoConverter,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
) -> None:
    options = video_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "gif-out"),
            "format": "gif",
            "preset": "original",
            "resolution": "custom",
            "custom.width": 160,
            "custom.height": 90,
            "fps": 8.0,
            "trim.start": 0.2,
            "trim.end": 1.2,
        },
    )
    result = video_tool.run_item(
        WorkItem(sample_video, extra={"index": 1}),
        options,
        RunContext(ff_services),
    )
    output = result.primary_output
    assert output is not None and output.is_file()
    with Image.open(output) as gif:
        assert gif.format == "GIF"
        assert gif.n_frames > 1
        assert gif.size == (160, 90)


@pytest.mark.ffmpeg
def test_video_merger_joins_multiple_inputs_with_normalized_streams(
    video_merger: VideoMerger,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
    media_tools,
) -> None:
    options = video_merger.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "merged-video"),
            "format": "mp4",
            "preset": "balanced",
            "resolution": "custom",
            "custom.width": 160,
            "custom.height": 90,
            "fps": 15.0,
            "audio.mode": "include",
            "audio.sample_rate": "44100",
            "audio.channels": "stereo",
            "audio.normalize": True,
        },
    )
    result = video_merger.run_item(
        WorkItem(
            sample_video,
            label="2 videos",
            extra={"index": 1, "sources": [str(sample_video), str(sample_video)]},
        ),
        options,
        RunContext(ff_services),
    )
    output = result.primary_output
    assert output is not None and output.is_file()
    info = probe(output, FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe))
    assert info.video is not None
    assert info.video.display_size == (160, 90)
    assert info.video.fps == pytest.approx(15, abs=0.1)
    assert info.audio_streams
    assert info.audio_streams[0].sample_rate == 44_100
    assert info.duration == pytest.approx(20, abs=0.5)


@pytest.mark.ffmpeg
def test_video_merger_refuses_to_replace_a_secondary_input(
    video_merger: VideoMerger,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
) -> None:
    secondary = tmp_path / f"{sample_video.stem}_merged.mp4"
    shutil.copyfile(sample_video, secondary)
    original = secondary.read_bytes()
    options = video_merger.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path),
            "output.naming_template": "{name}",
            "output.overwrite": "overwrite",
            "format": "mp4",
        },
    )
    with pytest.raises(ToolError, match="overwrite an input file"):
        video_merger.run_item(
            WorkItem(sample_video, extra={"index": 1, "sources": [str(sample_video), str(secondary)]}),
            options,
            RunContext(ff_services),
        )
    assert secondary.read_bytes() == original


@pytest.mark.ffmpeg
def test_gif_controls_reduce_frame_count_dimensions_and_file_size(
    video_tool: VideoConverter,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
) -> None:
    large = video_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "large-gif"),
            "format": "gif",
            "resolution": "original",
            "fps": 12.0,
            "gif.colors": 256,
            "gif.dither": "sierra2_4a",
        },
    )
    small = video_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "small-gif"),
            "format": "gif",
            "resolution": "custom",
            "custom.width": 160,
            "custom.height": 90,
            "fps": 5.0,
            "gif.colors": 32,
            "gif.dither": "none",
        },
    )
    large_output = video_tool.run_item(
        WorkItem(sample_video, extra={"index": 1}),
        large,
        RunContext(ff_services),
    ).primary_output
    small_output = video_tool.run_item(
        WorkItem(sample_video, extra={"index": 1}),
        small,
        RunContext(ff_services),
    ).primary_output
    assert large_output is not None and small_output is not None
    assert large_output.stat().st_size > small_output.stat().st_size
    with Image.open(large_output) as large_gif, Image.open(small_output) as small_gif:
        assert large_gif.n_frames > small_gif.n_frames
        assert small_gif.size == (160, 90)


@pytest.mark.ffmpeg
def test_audio_conversion_extracts_and_normalizes_a_video_track(
    audio_tool: AudioConverter,
    ff_services,
    sample_video: Path,
    tmp_path: Path,
    media_tools,
) -> None:
    options = audio_tool.resolve_options(
        ff_services,
        overrides={
            **_output_options(tmp_path / "audio-out"),
            "format": "wav",
            "preset": "custom",
            "channels": "mono",
            "sample_rate": "44100",
            "normalize": True,
            "trim.start": 0.5,
            "trim.end": 1.5,
        },
    )
    result = audio_tool.run_item(
        WorkItem(sample_video, extra={"index": 1}),
        options,
        RunContext(ff_services),
    )
    output = result.primary_output
    assert output is not None and output.is_file()
    info = probe(output, FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe))
    assert info.audio_streams
    assert info.audio_streams[0].channels == 1
    assert info.audio_streams[0].sample_rate == 44_100
    assert info.duration == pytest.approx(1, abs=0.15)
    assert result.meta["extracted_from_video"] is True
