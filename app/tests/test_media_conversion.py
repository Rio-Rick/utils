from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from app.core.control import JobControl
from app.core.errors import ProcessError, ToolError
from app.core.formatting import human_size
from app.core.naming import OutputPlanner
from app.engines.ffmpeg_engine import FFmpegConfig, probe
from app.engines.media_conversion import convert_to_target, parse_seconds, progress_duration
from app.engines.process import path_arg
from app.tools.audio.converter import AudioConverter
from app.tools.base import RunContext, WorkItem
from app.tools.video.converter import VideoConverter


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
