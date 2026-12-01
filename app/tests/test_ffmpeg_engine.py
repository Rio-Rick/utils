"""FFmpeg engine: reading FFprobe/FFmpeg output, probing real files and finding keyframes."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from app.core.control import JobControl
from app.core.dependency_manager import DependencyManager
from app.core.errors import Cancelled, DependencyMissing, ProcessError, ToolError
from app.engines.ffmpeg_engine import (
    FFmpegConfig,
    MediaInfo,
    StreamInfo,
    friendly_error,
    keyframe_times,
    parse_ffmpeg_banner,
    parse_ffprobe_json,
    parse_rate,
    probe,
)

# Reports captured from a real ``ffmpeg -i`` run (trimmed to what matters).
BANNER_ROTATED = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '/tmp/rot.mp4':
  Metadata:
    major_brand     : isom
    encoder         : Lavf62.3.100
  Duration: 00:00:03.00, start: 0.000000, bitrate: 79 kb/s
  Stream #0:0[0x1](und): Video: h264 (Constrained Baseline) (avc1 / 0x31637661), yuv420p(progressive), 320x180 [SAR 1:1 DAR 16:9], 5 kb/s, 25 fps, 25 tbr, 12800 tbn (default)
    Metadata:
      handler_name    : VideoHandler
    Side data:
      displaymatrix: rotation of 90.00 degrees
  Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 64 kb/s (default)
    Metadata:
      handler_name    : SoundHandler
"""

BANNER_ANAMORPHIC = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'sar.mp4':
  Duration: 00:00:03.00, start: 0.000000, bitrate: 8 kb/s
  Stream #0:0[0x1](und): Video: h264 (Constrained Baseline) (avc1 / 0x31637661), yuv420p(progressive), 320x180 [SAR 2:1 DAR 32:9], 5 kb/s, 25 fps, 25 tbr, 12800 tbn (default)
"""

BANNER_MKV = """\
Input #0, matroska,webm, from 'multi.mkv':
  Duration: 00:00:03.02, start: 0.000000, bitrate: 144 kb/s
  Stream #0:0: Video: h264 (Constrained Baseline), yuv420p(progressive), 320x180 [SAR 1:1 DAR 16:9], 25 fps, 25 tbr, 1k tbn, start 0.023000 (default)
    Metadata:
      DURATION        : 00:00:03.023000000
  Stream #0:1(eng): Audio: aac (LC), 44100 Hz, mono, fltp (default)
  Stream #0:2(ind): Audio: aac (LC), 44100 Hz, 5.1(side), fltp
  Stream #0:3: Subtitle: subrip (srt), start 0.023000
"""

BANNER_COVER = """\
Input #0, mp3, from 'cover.mp3':
  Duration: 00:03:21.50, start: 0.025056, bitrate: 320 kb/s
  Stream #0:0: Audio: mp3 (mp3float), 44100 Hz, stereo, fltp, 320 kb/s
  Stream #0:1: Video: png, rgb24(pc, gbr/unknown/unknown), 500x500 [SAR 1:1 DAR 1:1], 90k tbr, 90k tbn, start 0.025056 (attached pic)
"""

BANNER_WAV = """\
Input #0, wav, from 'a.wav':
  Duration: 00:00:01.00, bitrate: 1536 kb/s
  Stream #0:0: Audio: pcm_s16le ([1][0][0][0] / 0x0001), 48000 Hz, stereo, s16, 1536 kb/s
"""


class TestParseRate:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [("25/1", 25.0), ("30000/1001", 29.97), ("24", 24.0), ("12.5", 12.5), (30, 30.0), ("0/0", 0.0), ("", 0.0), ("abc", 0.0), ("1/0", 0.0), ("-5", 0.0), ("nan", 0.0)],
    )
    def test_rates(self, text: object, expected: float) -> None:
        assert parse_rate(text) == pytest.approx(expected, abs=0.01)


class TestParseFfprobeJson:
    def stream(self, **fields: object) -> dict[str, object]:
        base: dict[str, object] = {"index": 0, "codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001"}
        return base | fields

    def parse(self, *streams: dict[str, object], fmt: dict[str, object] | None = None) -> MediaInfo:
        default_format: dict[str, object] = {"duration": "12.5", "size": "1000", "bit_rate": "640"}
        return parse_ffprobe_json(Path("clip.mp4"), {"streams": list(streams), "format": default_format if fmt is None else fmt})

    def test_basic_fields(self) -> None:
        info = self.parse(self.stream(profile="High", pix_fmt="yuv420p", bit_rate="4000000", nb_frames="375"))
        video = info.video
        assert video is not None
        assert (video.codec, video.profile, video.pix_fmt, video.bit_rate, video.frames) == ("h264", "High", "yuv420p", 4_000_000, 375)
        assert video.fps == pytest.approx(29.97, abs=0.01)
        assert (info.duration, info.size, info.bit_rate, info.source) == (12.5, 1000, 640, "ffprobe")
        assert info.frame_count == 375

    def test_frame_count_falls_back_to_duration_times_fps(self) -> None:
        assert self.parse(self.stream(avg_frame_rate="25/1")).frame_count == round(12.5 * 25)

    @pytest.mark.parametrize("rotation", [-90, 90, 270])
    def test_display_matrix_rotation_swaps_the_displayed_size(self, rotation: int) -> None:
        video = self.parse(self.stream(side_data_list=[{"side_data_type": "Display Matrix", "rotation": rotation}])).video
        assert video is not None
        assert video.display_size == (1080, 1920)
        assert video.rotation == rotation % 360

    def test_180_degrees_keeps_the_size(self) -> None:
        video = self.parse(self.stream(side_data_list=[{"rotation": 180}])).video
        assert video is not None
        assert video.display_size == (1920, 1080)

    def test_legacy_rotate_tag(self) -> None:
        video = self.parse(self.stream(tags={"rotate": "90"})).video
        assert video is not None
        assert video.display_size == (1080, 1920)

    def test_sample_aspect_ratio_widens_the_display(self) -> None:
        video = self.parse(self.stream(width=720, height=576, sample_aspect_ratio="64:45")).video
        assert video is not None
        assert video.display_size == (round(720 * 64 / 45), 576)

    @pytest.mark.parametrize("sar", ["0:1", "N/A", "1:1", ""])
    def test_unknown_or_square_pixel_aspect_is_ignored(self, sar: str) -> None:
        video = self.parse(self.stream(sample_aspect_ratio=sar)).video
        assert video is not None
        assert video.display_size == (1920, 1080)

    def test_matroska_keeps_stream_durations_in_a_tag(self) -> None:
        info = self.parse(self.stream(tags={"DURATION": "00:01:30.500000000"}), fmt={})
        assert info.video is not None
        assert info.video.duration == pytest.approx(90.5)
        assert info.duration == pytest.approx(90.5)

    def test_cover_art_is_not_a_video(self) -> None:
        info = self.parse(
            {"index": 0, "codec_type": "audio", "codec_name": "mp3", "sample_rate": "44100", "channels": 2, "channel_layout": "stereo"},
            self.stream(index=1, codec_name="mjpeg", disposition={"attached_pic": 1}, avg_frame_rate="90000/1"),
        )
        assert info.video is None
        assert not info.has_video
        assert info.streams[1].attached_pic
        assert info.streams[1].fps == 0.0
        assert info.frame_count == 0

    def test_video_duration_never_exceeds_the_container(self) -> None:
        info = self.parse(self.stream(duration="30"), fmt={"duration": "12.5"})
        assert info.video_duration == 12.5
        shorter = self.parse(self.stream(duration="5"), fmt={"duration": "12.5"})
        assert shorter.video_duration == 5

    def test_audio_stream_details_and_tags(self) -> None:
        info = self.parse(
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "profile": "LC", "sample_rate": "48000", "channels": 6, "channel_layout": "5.1",
             "bit_rate": "384000", "tags": {"language": "eng", "title": "Commentary"}, "disposition": {"default": 1}}
        )
        (audio,) = info.audio_streams
        assert (audio.sample_rate, audio.channels, audio.channel_layout, audio.language, audio.title, audio.default) == (48000, 6, "5.1", "eng", "Commentary", True)
        assert audio.label == "AAC (LC), 5.1, 48 kHz, 384 kb/s, eng, \u201cCommentary\u201d"
        assert audio.codec_label == "AAC (LC)"

    def test_codec_label_names_long_codecs_as_they_are(self) -> None:
        (video,) = self.parse(self.stream(codec_name="mpeg2video", profile="Main")).video_streams
        assert video.codec_label == "mpeg2video (Main)"
        (short,) = self.parse(self.stream(codec_name="vp9")).video_streams
        assert short.codec_label == "VP9"
        (subtitle,) = self.parse({"index": 2, "codec_type": "subtitle", "codec_name": "subrip", "profile": "ignored"}).streams
        assert subtitle.codec_label == "subrip", "profiles only matter for audio and video"

    def test_garbage_values_never_raise(self) -> None:
        info = parse_ffprobe_json(Path("x"), {"streams": [{"index": "x", "codec_type": None, "width": "wide", "avg_frame_rate": "1/0"}, "junk"], "format": {"duration": "N/A", "tags": None}})
        assert info.duration == 0.0
        assert len(info.streams) == 1
        assert parse_ffprobe_json(Path("x"), {}).streams == ()

    def test_summary_rows(self) -> None:
        info = self.parse(
            self.stream(profile="High", pix_fmt="yuv420p", bit_rate="4000000", codec_long_name="H.264 / AVC"),
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000", "channels": 2, "channel_layout": "stereo"},
        )
        rows = dict(info.summary_rows())
        assert rows["File"] == "clip.mp4"
        assert rows["Duration"] == "00:00:12.500"
        assert rows["Resolution"] == "1920\u00d71080"
        assert rows["Frame rate"] == "29.97 fps"
        assert rows["Video codec"] == "H.264 / AVC (High)"
        assert rows["Video bitrate"] == "4.0 Mb/s"
        assert rows["Audio"] == "AAC, stereo, 48 kHz"


class TestParseFfmpegBanner:
    def parse(self, text: str) -> MediaInfo:
        return parse_ffmpeg_banner(Path("/nonexistent/clip"), text)

    def test_rotated_phone_video(self) -> None:
        info = self.parse(BANNER_ROTATED)
        video, audio = info.streams
        assert info.source == "ffmpeg"
        assert info.format_name == "mov,mp4,m4a,3gp,3g2,mj2"
        assert (info.duration, info.bit_rate) == (3.0, 79_000)
        assert (video.codec, video.profile, video.width, video.height, video.fps, video.pix_fmt) == ("h264", "Constrained Baseline", 320, 180, 25.0, "yuv420p")
        assert video.rotation == 90
        assert video.display_size == (180, 320)
        assert video.bit_rate == 5000
        assert video.default
        assert (audio.codec, audio.profile, audio.sample_rate, audio.channels, audio.channel_layout, audio.language) == ("aac", "LC", 44100, 1, "mono", "und")
        assert audio.label == "AAC (LC), mono, 44.1 kHz, 64 kb/s", "'und' (undetermined language) is not shown"

    def test_anamorphic(self) -> None:
        video = self.parse(BANNER_ANAMORPHIC).video
        assert video is not None
        assert video.sar == 2.0
        assert video.display_size == (640, 180)

    def test_matroska_with_several_audio_tracks_and_subtitles(self) -> None:
        info = self.parse(BANNER_MKV)
        assert info.format_name == "matroska,webm"
        assert [s.kind for s in info.streams] == ["video", "audio", "audio", "subtitle"]
        assert info.video is not None and info.video.fps == 25.0
        first, second = info.audio_streams
        assert (first.language, second.language) == ("eng", "ind")
        assert (second.channel_layout, second.channels) == ("5.1(side)", 6)
        assert info.streams[3].codec == "subrip"
        assert info.streams[3].profile == ""

    def test_cover_art_and_decoder_names(self) -> None:
        info = self.parse(BANNER_COVER)
        audio, cover = info.streams
        assert audio.profile == "", "the decoder name 'mp3float' is not a profile"
        assert cover.attached_pic
        assert cover.fps == 0.0
        assert (cover.width, cover.height) == (500, 500)
        assert info.video is None
        assert info.duration == pytest.approx(201.5)

    def test_wav_has_no_profile_from_the_format_tag(self) -> None:
        (audio,) = self.parse(BANNER_WAV).streams
        assert (audio.codec, audio.profile, audio.sample_rate, audio.channels) == ("pcm_s16le", "", 48000, 2)

    def test_unknown_duration_and_bitrate(self) -> None:
        info = self.parse("Input #0, mpegts, from 'x.ts':\n  Duration: N/A, start: 1.4, bitrate: N/A\n  Stream #0:0[0x100]: Video: mpeg2video (Main), yuv420p(tv), 720x576 [SAR 16:15 DAR 4:3], 25 fps, 25 tbr, 90k tbn\n")
        assert info.duration == 0.0
        assert info.bit_rate == 0
        assert info.video is not None
        assert (info.video.width, info.video.height, info.video.fps) == (720, 576, 25.0)

    def test_tbr_with_a_k_suffix_is_thousands(self) -> None:
        info = self.parse("Input #0, avi, from 'x':\n  Duration: 00:00:01.00, bitrate: 1 kb/s\n  Stream #0:0: Video: mjpeg, yuvj420p, 640x480, 1k tbr, 1k tbn\n")
        assert info.video is not None
        assert info.video.fps == 1000.0

    @pytest.mark.parametrize("text", ["", "garbage\nmore garbage", "x.mp4: Invalid data found"])
    def test_nothing_recognisable_is_an_error(self, text: str) -> None:
        with pytest.raises(ToolError):
            self.parse(text)


class TestFriendlyError:
    @pytest.mark.parametrize(
        ("detail", "fragment"),
        [
            ("moov atom not found", "incomplete"),
            ("Invalid data found when processing input", "not a valid media file"),
            ("No space left on device", "disk is full"),
            ("Unknown encoder 'libfoo'", "encoder"),
            ("Unrecognized option 'bogus'", "option"),
            ("Cannot allocate memory", "memory"),
        ],
    )
    def test_known_messages_are_translated(self, detail: str, fragment: str) -> None:
        error = friendly_error(ProcessError("ffmpeg failed", detail=detail), "movie.mp4")
        assert error.message.startswith("movie.mp4 ")
        assert fragment in error.message
        assert error.hint
        assert detail in error.detail

    def test_unknown_messages_are_kept(self) -> None:
        error = friendly_error(ProcessError("something odd", hint="try again", detail="trace"), "movie.mp4")
        assert (error.message, error.hint, error.detail) == ("something odd", "try again", "trace")


class TestFFmpegConfig:
    def test_missing_ffmpeg_explains_how_to_install(self) -> None:
        cfg = FFmpegConfig(install_hint="sudo apt install ffmpeg")
        with pytest.raises(DependencyMissing) as caught:
            cfg.command()
        assert "sudo apt install ffmpeg" in caught.value.hint
        assert "never runs this" in caught.value.hint

    def test_command_and_decode_arguments(self) -> None:
        cfg = FFmpegConfig(ffmpeg="/opt/ffmpeg", global_args=("-stats",), input_args=("-hwaccel", "auto"), loglevel="warning", threads=3)
        assert cfg.command() == ["/opt/ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning", "-stats"]
        assert cfg.decode_args() == ["-threads", "3", "-hwaccel", "auto"]
        assert FFmpegConfig(ffmpeg="/opt/ffmpeg").decode_args() == []

    def test_from_services_reads_the_settings(self, services) -> None:
        config = services.config
        config.set_many(
            "advanced",
            {
                "ffmpeg.global_args": "-benchmark",
                "ffmpeg.input_args": "-hwaccel auto",
                "ffmpeg.output_args": '-metadata "title=A B"',
                "ffmpeg.loglevel": "warning",
                "limits.process_timeout": 120,
            },
        )
        config.set("processing", "threads", 3)
        config.set("app", "priority", "low")
        cfg = FFmpegConfig.from_services(services)
        assert cfg.global_args == ("-benchmark",)
        assert cfg.input_args == ("-hwaccel", "auto")
        assert cfg.output_args == ("-metadata", "title=A B")
        assert (cfg.loglevel, cfg.timeout, cfg.threads, cfg.priority) == ("warning", 120.0, 3, "low")

    def test_from_services_without_ffmpeg_carries_the_install_hint(self, services) -> None:
        nothing = DependencyManager(services.config, which=lambda name, path: None)
        cfg = FFmpegConfig.from_services(types.SimpleNamespace(config=services.config, deps=nothing))
        assert cfg.ffmpeg is None
        assert cfg.install_hint
        with pytest.raises(DependencyMissing):
            cfg.require_ffmpeg()

    @pytest.mark.ffmpeg
    def test_custom_paths_from_the_settings_are_used(self, services, media_tools) -> None:
        services.config.set("advanced", "paths.ffmpeg", media_tools.ffmpeg)
        if media_tools.ffprobe:
            services.config.set("advanced", "paths.ffprobe", media_tools.ffprobe)
        cfg = FFmpegConfig.from_services(services)
        assert cfg.ffmpeg == media_tools.ffmpeg
        assert cfg.ffprobe == media_tools.ffprobe or cfg.ffprobe is None
        assert cfg.install_hint == ""


@pytest.mark.ffmpeg
class TestProbeRealFiles:
    """The same answers from FFprobe and from the ``ffmpeg -i`` fallback."""

    @pytest.fixture(params=["ffprobe", "ffmpeg"])
    def cfg(self, request: pytest.FixtureRequest, media_tools) -> FFmpegConfig:
        if request.param == "ffprobe" and not media_tools.ffprobe:
            pytest.skip("no ffprobe available")
        return FFmpegConfig(ffmpeg=media_tools.ffmpeg, ffprobe=media_tools.ffprobe if request.param == "ffprobe" else None)

    def test_sample_clip(self, cfg: FFmpegConfig, sample_video: Path) -> None:
        info = probe(sample_video, cfg)
        assert info.source == ("ffprobe" if cfg.ffprobe else "ffmpeg")
        assert info.duration == pytest.approx(10.0, abs=0.1)
        assert info.fps == 25.0
        assert info.frame_count == 250
        assert info.has_video
        video = info.video
        assert video is not None
        assert (video.codec, video.display_size, video.pix_fmt) == ("h264", (320, 180), "yuv420p")
        assert video.rotation == 0
        (audio,) = info.audio_streams
        assert (audio.codec, audio.sample_rate, audio.channels) == ("aac", 44100, 1)
        assert info.size == sample_video.stat().st_size
        assert dict(info.summary_rows())["Resolution"] == "320\u00d7180"

    def test_rotated_clip_reports_the_displayed_size(self, cfg: FFmpegConfig, rotated_video: Path) -> None:
        video = probe(rotated_video, cfg).video
        assert video is not None
        assert (video.width, video.height) == (320, 180)
        assert video.display_size == (180, 320)

    def test_anamorphic_clip_reports_the_displayed_size(self, cfg: FFmpegConfig, anamorphic_video: Path) -> None:
        video = probe(anamorphic_video, cfg).video
        assert video is not None
        assert video.display_size == (640, 180)

    def test_audio_only_file(self, cfg: FFmpegConfig, audio_only_file: Path) -> None:
        info = probe(audio_only_file, cfg)
        assert not info.has_video
        assert info.fps == 0.0
        assert info.frame_count == 0
        assert info.duration == pytest.approx(2.0, abs=0.1)
        assert info.audio_streams[0].codec == "pcm_s16le"

    def test_corrupt_file_is_reported_in_plain_words(self, cfg: FFmpegConfig, corrupt_video: Path) -> None:
        with pytest.raises(ToolError) as caught:
            probe(corrupt_video, cfg)
        assert caught.value.message.startswith("corrupt.mp4 ")
        assert any(phrase in caught.value.message for phrase in ("not a valid media file", "incomplete"))
        assert caught.value.hint

    def test_empty_file(self, cfg: FFmpegConfig, tmp_path: Path) -> None:
        empty = tmp_path / "empty.mp4"
        empty.touch()
        with pytest.raises(ToolError):
            probe(empty, cfg)

    def test_missing_file_and_directory(self, cfg: FFmpegConfig, tmp_path: Path) -> None:
        with pytest.raises(ToolError, match="was not found"):
            probe(tmp_path / "nope.mp4", cfg)
        with pytest.raises(ToolError, match="is not a file"):
            probe(tmp_path, cfg)

    def test_filename_that_looks_like_an_option_or_url(self, cfg: FFmpegConfig, sample_video: Path, tmp_path: Path) -> None:
        awkward = tmp_path / "-i http:%3a odd name.mp4"
        awkward.write_bytes(sample_video.read_bytes())
        assert probe(awkward, cfg).duration == pytest.approx(10.0, abs=0.1)

    def test_cancelled_before_it_starts(self, cfg: FFmpegConfig, sample_video: Path) -> None:
        control = JobControl()
        control.cancel()
        with pytest.raises(Cancelled):
            probe(sample_video, cfg, control=control)


@pytest.mark.ffmpeg
class TestKeyframes:
    @pytest.fixture
    def probing(self, ffmpeg_cfg: FFmpegConfig) -> FFmpegConfig:
        if not ffmpeg_cfg.ffprobe:
            pytest.skip("no ffprobe available")
        return ffmpeg_cfg

    def test_all_keyframes(self, probing: FFmpegConfig, sample_video: Path) -> None:
        video = probe(sample_video, probing).video
        assert video is not None
        assert keyframe_times(sample_video, probing, video.index) == pytest.approx([0.0, 2.0, 4.0, 6.0, 8.0], abs=0.05)

    def test_window(self, probing: FFmpegConfig, sample_video: Path) -> None:
        found = keyframe_times(sample_video, probing, 0, start=3.0, end=7.0)
        assert found == pytest.approx([4.0, 6.0], abs=0.05)
        assert keyframe_times(sample_video, probing, 0, end=1.0) == pytest.approx([0.0], abs=0.05)
        assert keyframe_times(sample_video, probing, 0, start=8.5) == []

    def test_needs_ffprobe(self, media_tools, sample_video: Path) -> None:
        with pytest.raises(DependencyMissing, match="FFprobe"):
            keyframe_times(sample_video, FFmpegConfig(ffmpeg=media_tools.ffmpeg), 0)

    def test_unreadable_file(self, probing: FFmpegConfig, corrupt_video: Path) -> None:
        with pytest.raises(ToolError):
            keyframe_times(corrupt_video, probing, 0)


class TestWithoutAnyBackend:
    def test_probe_explains_what_to_install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "cv2", None)  # makes `import cv2` fail even when OpenCV is installed
        file = tmp_path / "any.mp4"
        file.write_bytes(b"data")
        with pytest.raises(DependencyMissing, match="FFmpeg is not installed") as caught:
            probe(file, FFmpegConfig(install_hint="sudo dnf install ffmpeg"))
        assert "sudo dnf install ffmpeg" in caught.value.hint


@pytest.mark.ffmpeg
class TestOpenCvFallback:
    """When FFmpeg is missing, OpenCV (if installed) can still describe a video."""

    def test_probe_without_ffmpeg(self, sample_video: Path) -> None:
        pytest.importorskip("cv2")
        info = probe(sample_video, FFmpegConfig())
        assert info.source == "opencv"
        assert info.duration == pytest.approx(10.0, abs=0.2)
        assert info.fps == pytest.approx(25.0, abs=0.1)
        assert info.video is not None
        assert (info.video.width, info.video.height) == (320, 180)

    def test_unopenable_file(self, corrupt_video: Path) -> None:
        pytest.importorskip("cv2")
        with pytest.raises(ToolError, match="could not be opened"):
            probe(corrupt_video, FFmpegConfig())

