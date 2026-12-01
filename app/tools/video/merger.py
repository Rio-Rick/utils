"""FFmpeg-backed video merger for inputs that need common stream settings."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.naming import OutputPlanner, guard_output_sources
from app.engines.ffmpeg_engine import VIDEO_EXTENSIONS, FFmpegConfig, MediaInfo, probe
from app.engines.media_conversion import convert_to_target, stream_index
from app.engines.process import path_arg
from app.tools.base import (
    BatchTool,
    Category,
    InputMode,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
)

_FORMATS = ("mp4", "mkv", "mov", "webm")
_CODECS = ("auto", "h264", "hevc", "av1", "vp9")
_ENCODERS = {"h264": "libx264", "hevc": "libx265", "av1": "libsvtav1", "vp9": "libvpx-vp9"}
_CRF = {"high": 18, "balanced": 23, "small": 30}
_AUDIO_BITRATE = {"high": 192, "balanced": 128, "small": 96}


def _even(value: int) -> int:
    return max(2, value - value % 2)


def _target_size(options: Mapping[str, Any], first: MediaInfo) -> tuple[int, int]:
    video = first.video
    if video is None:
        raise ToolError(f"{first.path.name} has no video stream")
    source_width, source_height = video.display_size
    resolution = str(options["resolution"])
    if resolution == "first":
        return _even(source_width), _even(source_height)
    if resolution == "custom":
        width, height = int(options["custom.width"]), int(options["custom.height"])
        if width and height:
            return _even(width), _even(height)
        if width:
            return _even(width), _even(round(width * source_height / source_width))
        return _even(round(height * source_width / source_height)), _even(height)
    height = int(resolution)
    return _even(round(height * source_width / source_height)), _even(height)


def _channel_layout(options: Mapping[str, Any], first: MediaInfo) -> tuple[int, str]:
    choice = str(options["audio.channels"])
    if choice == "mono":
        return 1, "mono"
    if choice == "stereo":
        return 2, "stereo"
    channels = first.audio_streams[0].channels
    if not 1 <= channels <= 8:
        return 2, "stereo"
    return channels, {1: "mono", 2: "stereo", 3: "2.1", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}[channels]


@register_tool
class VideoMerger(BatchTool):
    """Concatenate multiple videos after normalizing size, frame rate and audio layout."""

    id = "video.merger"
    name = "Video Merger"
    description = "Join selected videos in order, normalizing dimensions, frame rate and audio layout."
    category = Category.VIDEO
    icon = "merge"
    keywords = ("video", "merge", "join", "concat", "combine")
    config_domain = "video"
    config_section = "merger"
    config_title = "Video tools"
    requires = ("ffmpeg",)
    input_mode = InputMode.MERGE
    input_extensions = VIDEO_EXTENSIONS
    file_hint = "Select at least two videos in the order you want them joined"
    order = 30
    options = (
        Setting("format", Kind.CHOICE, "mp4", "Output format", choices=_FORMATS, group="Output"),
        Setting("preset", Kind.CHOICE, "balanced", "Quality preset", choices=("high", "balanced", "small", "custom"), group="Quality"),
        Setting(
            "resolution",
            Kind.CHOICE,
            "first",
            "Resolution",
            "The first video sets the default size; other videos are fitted with letterboxing.",
            choices=("first", "2160", "1440", "1080", "720", "480", "custom"),
            group="Video",
        ),
        Setting("custom.width", Kind.INT, 1280, "Maximum width", minimum=0, maximum=16384, unit="px", group="Video", visible_if={"resolution": ("custom",)}),
        Setting("custom.height", Kind.INT, 720, "Maximum height", minimum=0, maximum=16384, unit="px", group="Video", visible_if={"resolution": ("custom",)}),
        Setting("fps", Kind.FLOAT, 0.0, "Frame rate", "0 uses the first video's rate, or 25 fps when unknown.", minimum=0, maximum=240, unit="fps", group="Video"),
        Setting("video.codec", Kind.CHOICE, "auto", "Video codec", choices=_CODECS, advanced=True, group="Video"),
        Setting("video.crf", Kind.INT, 23, "Quality (CRF)", minimum=0, maximum=63, advanced=True, group="Video", visible_if={"preset": ("custom",)}),
        Setting("video.bitrate_kbps", Kind.INT, 0, "Video bitrate", "0 uses the quality value (CRF).", minimum=0, maximum=200_000, unit="kb/s", advanced=True, group="Video", visible_if={"preset": ("custom",)}),
        Setting("video.encoder_preset", Kind.CHOICE, "medium", "Encoder speed", choices=("ultrafast", "fast", "medium", "slow"), advanced=True, group="Video", visible_if={"preset": ("custom",)}),
        Setting("audio.mode", Kind.CHOICE, "include", "Audio", choices=("include", "video_only"), choice_labels={"include": "Include first audio track", "video_only": "Video only"}, group="Audio"),
        Setting("audio.sample_rate", Kind.CHOICE, "first", "Sample rate", choices=("first", "44100", "48000", "96000"), group="Audio", visible_if={"audio.mode": ("include",)}),
        Setting("audio.channels", Kind.CHOICE, "stereo", "Channels", choices=("first", "mono", "stereo"), group="Audio", visible_if={"audio.mode": ("include",)}),
        Setting("audio.bitrate_kbps", Kind.INT, 128, "Audio bitrate", minimum=32, maximum=512, unit="kb/s", advanced=True, group="Audio", visible_if={"audio.mode": ("include",), "preset": ("custom",)}),
        Setting("audio.normalize", Kind.BOOL, False, "Normalize loudness", group="Audio", visible_if={"audio.mode": ("include",)}),
        Setting("metadata.preserve", Kind.BOOL, True, "Preserve first video's metadata", advanced=True, group="Metadata"),
        Setting("max_inputs", Kind.INT, 32, "Maximum input videos", minimum=2, maximum=128, advanced=True, group="Safety"),
        *output_settings(),
    )

    def check_options(self, options: Mapping[str, Any]) -> None:
        if options["resolution"] == "custom" and not (options["custom.width"] or options["custom.height"]):
            raise ToolError("Set a custom width or height", hint="Use 0 for the dimension calculated from the aspect ratio.")
        output_format = str(options["format"])
        codec = str(options["video.codec"])
        if output_format == "webm" and codec not in {"auto", "vp9", "av1"}:
            raise ToolError("WebM supports VP9 or AV1 video", hint="Choose a compatible codec or set Video codec to Auto.")
        if output_format != "webm" and codec == "vp9":
            raise ToolError("VP9 output is only supported by WebM in this tool")
        effective_codec = ("vp9" if output_format == "webm" else "h264") if codec == "auto" else codec
        if options["preset"] == "custom" and int(options["video.crf"]) > 51 and effective_codec in {"h264", "hevc"}:
            raise ToolError("H.264 and H.265 quality values must be between 0 and 51")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) < 2:
            raise ToolError("Select at least two videos to merge")
        if len(sources) > int(options["max_inputs"]):
            raise ToolError(
                f"Too many input videos ({len(sources):,})",
                hint=f"The current limit is {int(options['max_inputs']):,}; raise it only if the machine has enough memory.",
            )
        config = FFmpegConfig.from_services(ctx.services)
        infos: list[MediaInfo] = []
        video_indices: list[int] = []
        audio_indices: list[int] = []
        for position, source in enumerate(sources, start=1):
            ctx.control.check()
            info = probe(source, config, control=ctx.control)
            if info.video is None:
                raise ToolError(f"{source.name} has no video stream")
            infos.append(info)
            video_indices.append(stream_index(info.video_streams, 0, "video"))
            if options["audio.mode"] == "include":
                if not info.audio_streams:
                    raise ToolError(
                        f"{source.name} has no audio stream",
                        hint="Choose Video only, or include an audio track in every selected video.",
                    )
                audio_indices.append(stream_index(info.audio_streams, 0, "audio"))
            ctx.progress(position / len(sources) * 0.1, f"Inspecting {source.name}")

        width, height = _target_size(options, infos[0])
        first_video = infos[0].video
        assert first_video is not None
        fps = float(options["fps"]) or first_video.fps or 25.0
        if not 0 < fps <= 240:
            raise ToolError("Frame rate must be greater than zero and at most 240 fps")
        include_audio = options["audio.mode"] == "include"
        channels, layout = _channel_layout(options, infos[0]) if include_audio else (0, "")
        sample_rate = (
            int(options["audio.sample_rate"])
            if include_audio and options["audio.sample_rate"] != "first"
            else (infos[0].audio_streams[0].sample_rate or 48_000 if include_audio else 0)
        )
        filters: list[str] = []
        for index, video_index in enumerate(video_indices):
            filters.append(
                f"[{index}:v:{video_index}]scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g},"
                f"format=yuv420p,setpts=PTS-STARTPTS[v{index}]"
            )
            if include_audio:
                filters.append(
                    f"[{index}:a:{audio_indices[index]}]aresample={sample_rate}:async=1,"
                    f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts={layout},"
                    f"asetpts=PTS-STARTPTS[a{index}]"
                )
        concat_inputs = "".join(
            f"[v{index}]" + (f"[a{index}]" if include_audio else "")
            for index in range(len(sources))
        )
        graph = ";".join(
            [*filters, f"{concat_inputs}concat=n={len(sources)}:v=1:a={1 if include_audio else 0}[vout]" + ("[aout]" if include_audio else "")]
        )
        audio_map = "[aout]"
        if include_audio and options["audio.normalize"]:
            graph += ";[aout]loudnorm=I=-16:TP=-1.5:LRA=11[normalized]"
            audio_map = "[normalized]"

        extension = str(options["format"])
        codec = str(options["video.codec"])
        if codec == "auto":
            codec = "vp9" if extension == "webm" else "h264"
        if extension == "webm" and codec not in {"vp9", "av1"}:
            raise ToolError("WebM supports VP9 or AV1 video")
        if extension != "webm" and codec == "vp9":
            raise ToolError("VP9 output is only supported by WebM in this tool")
        audio_codec = "opus" if extension == "webm" else "aac"
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
        )
        total_duration = sum(info.video_duration or info.duration for info in infos)
        target = planner.plan(
            sources[0],
            extension,
            {"name": f"{sources[0].stem}_merged", "format": extension},
            base_dir=item.base_dir,
            index=int(item.extra.get("index", 1)),
        )
        with target:
            guard_output_sources(target, sources)
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")

            def command(output: Path) -> list[str]:
                argv = config.command() + ["-y"]
                for source in sources:
                    argv.extend((*config.decode_args(), "-i", path_arg(source)))
                argv.extend(("-filter_complex", graph, "-map", "[vout]"))
                if include_audio:
                    argv.extend(("-map", audio_map))
                argv.extend(("-c:v", _ENCODERS[codec]))
                preset = str(options["preset"])
                if preset == "custom":
                    quality = int(options["video.crf"])
                    bitrate = int(options["video.bitrate_kbps"])
                    if bitrate:
                        argv.extend(("-b:v", f"{bitrate}k"))
                    else:
                        if codec == "vp9":
                            argv.extend(("-b:v", "0"))
                        argv.extend(("-crf", str(quality)))
                    if codec in {"h264", "hevc"}:
                        argv.extend(("-preset", str(options["video.encoder_preset"])))
                    elif codec == "av1":
                        speed = {"ultrafast": "12", "fast": "9", "medium": "7", "slow": "5"}[str(options["video.encoder_preset"])]
                        argv.extend(("-preset", speed))
                else:
                    argv.extend(("-crf", str(_CRF[preset])))
                    if codec == "vp9":
                        argv.extend(("-b:v", "0"))
                    if codec in {"h264", "hevc"}:
                        argv.extend(("-preset", "medium"))
                if include_audio:
                    argv.extend(("-c:a", "libopus" if audio_codec == "opus" else "aac"))
                    bitrate = int(options["audio.bitrate_kbps"]) if preset == "custom" else _AUDIO_BITRATE[preset]
                    argv.extend(("-b:a", f"{bitrate}k", "-ar", str(sample_rate), "-ac", str(channels)))
                else:
                    argv.extend(("-an",))
                argv.extend(("-map_metadata", "0" if options["metadata.preserve"] else "-1"))
                if config.threads > 0:
                    argv.extend(("-threads", str(config.threads)))
                if extension in {"mp4", "mov"}:
                    argv.extend(("-movflags", "+faststart"))
                argv.extend(config.output_args)
                argv.append(path_arg(output))
                return argv

            output = convert_to_target(
                config,
                target,
                command,
                duration=total_duration,
                control=ctx.control,
                progress=lambda fraction, message: ctx.progress(0.1 + fraction * 0.9, message),
                log=ctx.log,
            )
        return ItemResult(
            outputs=[output],
            message=f"{len(sources)} videos merged · {width}×{height} · {fps:g} fps",
            meta={
                "inputs": len(sources),
                "duration": total_duration,
                "format": extension,
                "video_codec": codec,
                "resolution": [width, height],
                "audio": include_audio,
            },
        )


__all__ = ["VideoMerger"]
