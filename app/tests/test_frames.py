"""Frame planning (which moments to extract) and frame sources (reading single frames)."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.core.control import JobControl
from app.core.errors import Cancelled, DependencyMissing, ToolError
from app.engines.ffmpeg_engine import FFmpegConfig, MediaInfo, StreamInfo, probe
from app.engines.frames import (
    ExtractionSpec,
    FFmpegFrameSource,
    OpenCVFrameSource,
    nice_interval,
    open_frame_source,
    parse_timestamps,
    plan_frames,
    validate_spec,
)
from app.tests.media import color_at_second, nearest_color


# --------------------------------------------------------------------------- planning (no video needed)
def times(duration: float, spec: ExtractionSpec, fps: float = 25.0, keyframes=None) -> list[float]:
    return plan_frames(duration, fps, spec, keyframes).times


class TestSecondsMode:
    def test_every_x_seconds_stops_before_the_end(self) -> None:
        assert times(10, ExtractionSpec(mode="seconds", interval_seconds=2)) == [0, 2, 4, 6, 8]

    def test_fractional_interval_has_no_float_drift(self) -> None:
        found = times(1, ExtractionSpec(mode="seconds", interval_seconds=0.1))
        assert len(found) == 10
        assert found[-1] == pytest.approx(0.9)

    def test_interval_longer_than_the_video_gives_the_first_frame(self) -> None:
        assert times(10, ExtractionSpec(mode="seconds", interval_seconds=60)) == [0]

    def test_range(self) -> None:
        assert times(10, ExtractionSpec(mode="seconds", interval_seconds=2, start=2, end=8)) == [2, 4, 6]

    def test_frame_numbers_follow_the_frame_rate(self) -> None:
        plan = plan_frames(10, 25, ExtractionSpec(mode="seconds", interval_seconds=2))
        assert [f.number for f in plan.frames] == [0, 50, 100, 150, 200]
        assert plan.interval == 2

    def test_unknown_frame_rate_gives_no_numbers(self) -> None:
        plan = plan_frames(10, 0, ExtractionSpec(mode="seconds", interval_seconds=5))
        assert [f.number for f in plan.frames] == [-1, -1]

    @pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
    def test_invalid_interval(self, bad: float) -> None:
        with pytest.raises(ToolError, match="interval"):
            plan_frames(10, 25, ExtractionSpec(mode="seconds", interval_seconds=bad))


class TestFramesMode:
    def test_every_n_frames(self) -> None:
        plan = plan_frames(10, 25, ExtractionSpec(mode="frames", interval_frames=50))
        assert plan.times == pytest.approx([0, 2, 4, 6, 8])
        assert [f.number for f in plan.frames] == [0, 50, 100, 150, 200]

    def test_ntsc_rate(self) -> None:
        plan = plan_frames(10, 30000 / 1001, ExtractionSpec(mode="frames", interval_frames=30))
        assert plan.interval == pytest.approx(30 * 1001 / 30000)
        assert [f.number for f in plan.frames][:4] == [0, 30, 60, 90]

    def test_needs_the_frame_rate(self) -> None:
        with pytest.raises(ToolError, match="frame rate"):
            plan_frames(10, 0, ExtractionSpec(mode="frames", interval_frames=10))


class TestCountMode:
    def test_centres_of_equal_parts(self) -> None:
        assert times(10, ExtractionSpec(mode="count", count=5)) == pytest.approx([1, 3, 5, 7, 9])

    def test_single_image_is_the_middle(self) -> None:
        assert times(10, ExtractionSpec(mode="count", count=1)) == pytest.approx([5])

    def test_range(self) -> None:
        assert times(10, ExtractionSpec(mode="count", count=2, start=2, end=6)) == pytest.approx([3, 5])

    def test_never_reaches_the_end(self) -> None:
        assert max(times(10, ExtractionSpec(mode="count", count=400))) < 10

    def test_zero_images(self) -> None:
        with pytest.raises(ToolError):
            plan_frames(10, 25, ExtractionSpec(mode="count", count=0))


class TestAutoMode:
    @pytest.mark.parametrize(
        ("duration", "target", "interval", "count"),
        [(95, 25, 5, 19), (3600, 25, 180, 20), (10, 100, 0.1, 100), (60, 6, 10, 6)],
    )
    def test_picks_a_round_interval(self, duration: float, target: int, interval: float, count: int) -> None:
        plan = plan_frames(duration, 25, ExtractionSpec(mode="auto", auto_target=target))
        assert plan.interval == interval
        assert len(plan) == count
        assert len(plan) <= target

    @pytest.mark.parametrize(
        ("ideal", "expected"),
        [(0.05, 0.1), (3.8, 5), (5, 5), (5.0000001, 5), (61, 90), (3601, 5400), (90000, 172800)],
    )
    def test_nice_interval(self, ideal: float, expected: float) -> None:
        assert nice_interval(ideal) == expected


class TestTimestampsMode:
    def spec(self, text: str, **extra) -> ExtractionSpec:
        return ExtractionSpec(mode="timestamps", timestamps=text, **extra)

    def test_mixed_notations_are_sorted_and_deduplicated(self) -> None:
        assert times(600, self.spec("1:15, 30  1:15\n0:30.0004; 2m")) == [30, 75, 120]

    def test_list_input(self) -> None:
        assert times(600, ExtractionSpec(mode="timestamps", timestamps=[90, "0:10"])) == [10, 90]

    def test_times_past_the_end_are_skipped_with_a_note(self) -> None:
        plan = plan_frames(100, 25, self.spec("10 50 200 900"))
        assert plan.times == [10, 50]
        assert any("2 timestamps were outside" in note for note in plan.notes)

    def test_the_very_end_means_the_last_frame(self) -> None:
        assert times(100, self.spec("100"), fps=25) == pytest.approx([99.96])

    def test_range_applies(self) -> None:
        assert times(100, self.spec("5 20 90", start=10, end=50)) == [20]

    def test_works_without_a_known_duration(self) -> None:
        assert times(0, self.spec("5 3000")) == [5, 3000]

    @pytest.mark.parametrize("text", ["", "   ", ",;"])
    def test_nothing_given(self, text: str) -> None:
        with pytest.raises(ToolError, match="No timestamps"):
            plan_frames(100, 25, self.spec(text))

    def test_invalid_entries_are_named(self) -> None:
        with pytest.raises(ToolError, match=r"Invalid timestamp: abc, 1:99") as caught:
            plan_frames(100, 25, self.spec("10 abc 1:99"))
        assert "1:30" in caught.value.hint

    def test_none_inside_the_video(self) -> None:
        with pytest.raises(ToolError, match="None of the timestamps"):
            plan_frames(100, 25, self.spec("500 600"))

    def test_parse_timestamps(self) -> None:
        assert parse_timestamps("1h 2m3s 45") == [3600, 123, 45]
        assert parse_timestamps([1.5, "2"]) == [1.5, 2]
        with pytest.raises(ToolError):
            parse_timestamps([-1])
        with pytest.raises(ToolError):
            parse_timestamps([float("nan")])


class TestKeyframesMode:
    KEYS = [0.0, 2.0, 4.0, 6.0, 8.0]

    def test_uses_the_keyframes(self) -> None:
        assert times(10, ExtractionSpec(mode="keyframes"), keyframes=self.KEYS) == self.KEYS

    def test_range(self) -> None:
        assert times(10, ExtractionSpec(mode="keyframes", start=3, end=7), keyframes=self.KEYS) == [4, 6]

    def test_too_many_are_thinned_evenly_with_a_note(self) -> None:
        keys = [float(n) for n in range(1000)]
        plan = plan_frames(1000, 25, ExtractionSpec(mode="keyframes", max_frames=5), keys)
        assert plan.times == [0, 250, 500, 749, 999] or plan.times[0] == 0 and plan.times[-1] == 999
        assert len(plan) == 5
        assert any("1,000 keyframes" in note for note in plan.notes)

    def test_single_survivor_is_the_middle_one(self) -> None:
        assert times(10, ExtractionSpec(mode="keyframes", max_frames=1), keyframes=self.KEYS) == [4.0]

    def test_missing_information(self) -> None:
        with pytest.raises(ToolError, match="Keyframe positions"):
            plan_frames(10, 25, ExtractionSpec(mode="keyframes"), None)

    def test_none_in_range(self) -> None:
        with pytest.raises(ToolError, match="No keyframes"):
            plan_frames(10, 25, ExtractionSpec(mode="keyframes", start=8.5), self.KEYS)


class TestRangeAndLimits:
    def test_start_after_the_end(self) -> None:
        with pytest.raises(ToolError, match="not before the end"):
            plan_frames(10, 25, ExtractionSpec(start=10))

    def test_end_before_start(self) -> None:
        with pytest.raises(ToolError, match="after the start"):
            plan_frames(10, 25, ExtractionSpec(start=5, end=4))

    def test_end_beyond_the_video_is_clamped_with_a_note(self) -> None:
        plan = plan_frames(10, 25, ExtractionSpec(mode="seconds", interval_seconds=5, end=99))
        assert plan.times == [0, 5]
        assert plan.end == 10
        assert any("end time is after" in note for note in plan.notes)

    def test_too_many_frames_is_refused_before_building_them(self) -> None:
        with pytest.raises(ToolError, match=r"more than the limit of 400") as caught:
            plan_frames(36000, 25, ExtractionSpec(mode="seconds", interval_seconds=1e-9))
        assert "longer interval" in caught.value.hint
        with pytest.raises(ToolError, match="limit"):
            plan_frames(100, 25, ExtractionSpec(mode="count", count=500, max_frames=100))

    def test_unknown_length_only_works_with_timestamps(self) -> None:
        with pytest.raises(ToolError, match="unknown"):
            plan_frames(0, 25, ExtractionSpec(mode="count"))

    @pytest.mark.parametrize(
        "spec",
        [ExtractionSpec(mode="bogus"), ExtractionSpec(start=-1), ExtractionSpec(end=float("nan")), ExtractionSpec(max_frames=0), ExtractionSpec(mode="frames", interval_frames=0)],
    )
    def test_invalid_specs(self, spec: ExtractionSpec) -> None:
        with pytest.raises(ToolError):
            plan_frames(10, 25, spec)

    def test_validate_spec_needs_no_video(self) -> None:
        validate_spec(ExtractionSpec(mode="timestamps", timestamps="0:30"))
        validate_spec(ExtractionSpec(mode="seconds", interval_seconds=0.5, start=3, end=9))
        with pytest.raises(ToolError, match="No timestamps"):
            validate_spec(ExtractionSpec(mode="timestamps"))
        with pytest.raises(ToolError, match="Invalid timestamp"):
            validate_spec(ExtractionSpec(mode="timestamps", timestamps="soon"))
        with pytest.raises(ToolError, match="after the start"):
            validate_spec(ExtractionSpec(start=5, end=5))
        with pytest.raises(ToolError, match="interval"):
            validate_spec(ExtractionSpec(mode="seconds", interval_seconds=0))


# --------------------------------------------------------------------------- frame sources (real FFmpeg)
def centre_color(image: Image.Image) -> str:
    return nearest_color(image.getpixel((image.width // 2, image.height // 2))[:3])


def test_ffmpeg_frame_stdout_limit_uses_scaled_output_dimensions(tmp_path: Path) -> None:
    captured = {}

    class FakeConfig:
        ffmpeg = "ffmpeg"
        ffprobe = None
        output_args: tuple[str, ...] = ()
        timeout = None

        @staticmethod
        def require_ffmpeg() -> str:
            return "ffmpeg"

        @staticmethod
        def command() -> list[str]:
            return ["ffmpeg"]

        @staticmethod
        def decode_args() -> list[str]:
            return []

        @staticmethod
        def run(_argv, **options):
            captured.update(options)
            return SimpleNamespace(stdout=b"P6\n2 2\n255\n" + bytes(12))

    source = FFmpegFrameSource(
        FakeConfig(),
        tmp_path / "large.mp4",
        MediaInfo(
            tmp_path / "large.mp4",
            streams=(StreamInfo(index=0, kind="video", width=10_000, height=5_000),),
        ),
    )
    image = source.frame_at(0, size=(2, 2))
    assert image is not None and image.size == (2, 2)
    assert captured["stdout_limit"] == 4096 + 3 * 2 * 2
    image.close()


@pytest.fixture
def source(ffmpeg_cfg: FFmpegConfig, sample_video: Path):
    src = FFmpegFrameSource(ffmpeg_cfg, sample_video, probe(sample_video, ffmpeg_cfg))
    yield src
    src.close()


@pytest.mark.ffmpeg
class TestFFmpegFrameSource:
    @pytest.mark.parametrize("second", [0, 1, 3, 5, 6, 9])
    def test_seeks_to_the_right_moment(self, source: FFmpegFrameSource, second: int) -> None:
        image = source.frame_at(second + 0.5)
        assert image is not None
        assert image.mode == "RGB"
        assert image.size == (320, 180)
        assert centre_color(image) == color_at_second(second)

    def test_scales_to_exactly_the_requested_size(self, source: FFmpegFrameSource) -> None:
        image = source.frame_at(4.5, size=(160, 90))
        assert image is not None
        assert image.size == (160, 90)
        assert centre_color(image) == color_at_second(4)
        stretched = source.frame_at(4.5, size=(100, 100))
        assert stretched is not None and stretched.size == (100, 100)

    def test_the_end_of_the_video_still_gives_the_last_frame(self, source: FFmpegFrameSource) -> None:
        image = source.frame_at(9.99)
        assert image is not None
        assert centre_color(image) == color_at_second(9)

    def test_far_beyond_the_end_gives_nothing_but_no_error(self, source: FFmpegFrameSource) -> None:
        assert source.frame_at(500) is None
        assert source.last_error is None

    def test_fast_seek_returns_the_keyframe_before(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path) -> None:
        fast = FFmpegFrameSource(ffmpeg_cfg, sample_video, probe(sample_video, ffmpeg_cfg), fast_seek=True)
        for requested, second in [(0.5, 0), (3.5, 2), (5.9, 4), (9.7, 8)]:
            image = fast.frame_at(requested)
            assert image is not None, requested
            assert centre_color(image) == color_at_second(second), f"the keyframe before {requested} s starts second {second}"

    def test_fast_seek_outputs_exactly_one_picture(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path) -> None:
        fast = FFmpegFrameSource(ffmpeg_cfg, sample_video, probe(sample_video, ffmpeg_cfg), fast_seek=True)
        result = ffmpeg_cfg.run(fast._argv(3.5, (320, 180)), capture_stdout=True)
        assert len(result.stdout) == len(b"P6\n320 180\n255\n") + 320 * 180 * 3

    def test_rotated_video_comes_out_upright(self, ffmpeg_cfg: FFmpegConfig, rotated_video: Path) -> None:
        src = FFmpegFrameSource(ffmpeg_cfg, rotated_video, probe(rotated_video, ffmpeg_cfg))
        assert src.display_size == (180, 320)
        image = src.frame_at(2.5)
        assert image is not None
        assert image.size == (180, 320)
        scaled = src.frame_at(2.5, size=(90, 160))
        assert scaled is not None
        assert scaled.size == (90, 160)
        assert centre_color(scaled) == color_at_second(2)

    def test_anamorphic_video_gets_square_pixels(self, ffmpeg_cfg: FFmpegConfig, anamorphic_video: Path) -> None:
        src = FFmpegFrameSource(ffmpeg_cfg, anamorphic_video, probe(anamorphic_video, ffmpeg_cfg))
        assert src.display_size == (640, 180)
        image = src.frame_at(1.5)
        assert image is not None
        assert image.size == (640, 180)
        small = src.frame_at(1.5, size=(320, 90))
        assert small is not None and small.size == (320, 90)

    def test_audio_only_file_has_no_frames(self, ffmpeg_cfg: FFmpegConfig, audio_only_file: Path) -> None:
        with pytest.raises(ToolError, match="has no video"):
            FFmpegFrameSource(ffmpeg_cfg, audio_only_file, probe(audio_only_file, ffmpeg_cfg))

    def test_cancellation(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path) -> None:
        control = JobControl()
        src = FFmpegFrameSource(ffmpeg_cfg, sample_video, probe(sample_video, ffmpeg_cfg), control=control)
        assert src.frame_at(1.5) is not None
        control.cancel()
        with pytest.raises(Cancelled):
            src.frame_at(2.5)

    def test_users_input_arguments_reach_ffmpeg_and_errors_are_explained(self, media_tools, sample_video: Path) -> None:
        cfg = FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe, input_args=("-no_such_option_xyz", "1"))
        src = FFmpegFrameSource(FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe), sample_video, probe(sample_video, cfg))
        bad = FFmpegFrameSource(cfg, sample_video, probe(sample_video, FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe)))
        assert bad.frame_at(1.5) is None
        assert bad.last_error is not None
        assert "Settings" in bad.last_error.hint
        assert src.frame_at(1.5) is not None

    def test_users_output_arguments_reach_ffmpeg(self, media_tools, sample_video: Path) -> None:
        cfg = FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe, output_args=("-no_such_option_xyz", "1"))
        source = FFmpegFrameSource(cfg, sample_video, probe(sample_video, cfg))
        assert source.frame_at(1.5) is None
        assert source.last_error is not None
        assert "Settings" in source.last_error.hint

    def test_awkward_file_name(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path, tmp_path: Path) -> None:
        awkward = tmp_path / "-ss 5 [x] 'q' http:%3a.mp4"
        awkward.write_bytes(sample_video.read_bytes())
        src = FFmpegFrameSource(ffmpeg_cfg, awkward, probe(awkward, ffmpeg_cfg))
        image = src.frame_at(1.5)
        assert image is not None
        assert centre_color(image) == color_at_second(1)

    def test_without_ffmpeg(self, sample_video: Path, ffmpeg_cfg: FFmpegConfig) -> None:
        info = probe(sample_video, ffmpeg_cfg)
        with pytest.raises(DependencyMissing):
            FFmpegFrameSource(FFmpegConfig(), sample_video, info)


@pytest.mark.ffmpeg
class TestOpenCVFrameSource:
    def test_reads_frames_and_scales(self, sample_video: Path) -> None:
        pytest.importorskip("cv2")
        src = OpenCVFrameSource(sample_video)
        try:
            assert src.display_size == (320, 180)
            image = src.frame_at(6.5)
            assert image is not None
            assert image.mode == "RGB"
            assert centre_color(image) in {color_at_second(6), color_at_second(5)}
            small = src.frame_at(6.5, size=(160, 90))
            assert small is not None and small.size == (160, 90)
            assert src.frame_at(500) is None
        finally:
            src.close()

    def test_unreadable_file(self, corrupt_video: Path) -> None:
        pytest.importorskip("cv2")
        with pytest.raises(ToolError, match="could not be opened"):
            OpenCVFrameSource(corrupt_video)

    def test_cancellation(self, sample_video: Path) -> None:
        pytest.importorskip("cv2")
        control = JobControl()
        src = OpenCVFrameSource(sample_video, control=control)
        control.cancel()
        with pytest.raises(Cancelled):
            src.frame_at(1.5)
        src.close()


@pytest.mark.ffmpeg
class TestOpenFrameSource:
    def test_prefers_ffmpeg(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path) -> None:
        src = open_frame_source(sample_video, ffmpeg_cfg, probe(sample_video, ffmpeg_cfg))
        assert src.backend == "ffmpeg"

    def test_falls_back_to_opencv(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path) -> None:
        pytest.importorskip("cv2")
        src = open_frame_source(sample_video, FFmpegConfig(), probe(sample_video, ffmpeg_cfg))
        assert src.backend == "opencv"
        src.close()

    def test_nothing_available(self, ffmpeg_cfg: FFmpegConfig, sample_video: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        info = probe(sample_video, ffmpeg_cfg)
        monkeypatch.setitem(sys.modules, "cv2", None)
        with pytest.raises(DependencyMissing) as caught:
            open_frame_source(sample_video, FFmpegConfig(install_hint="sudo pacman -S ffmpeg"), info)
        assert "sudo pacman -S ffmpeg" in caught.value.hint
