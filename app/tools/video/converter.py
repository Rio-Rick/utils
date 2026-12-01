"""FFmpeg-backed video converter."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.formatting import human_size
from app.core.naming import OutputPlanner
from app.engines.ffmpeg_engine import VIDEO_EXTENSIONS, FFmpegConfig, MediaInfo, probe
from app.engines.media_conversion import (
    convert_to_target,
    parse_seconds,
    seconds_arg,
    stream_index,
)
from app.engines.process import path_arg
from app.tools.base import (
    BatchTool,
    Category,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
)

VIDEO_FORMATS = ("mp4", "mkv", "avi", "mov", "webm", "gif")
_RESOLUTIONS = ("original", "2160", "1440", "1080", "720", "480", "360", "240", "custom")
_VIDEO_ENCODERS = {
    "h264": "libx264",
    "hevc": "libx265",
    "av1": "libsvtav1",
    "vp9": "libvpx-vp9",
    "mpeg4": "mpeg4",
}
_AUDIO_ENCODERS = {
    "aac": "aac",
    "mp3": "libmp3lame",
    "opus": "libopus",
    "vorbis": "libvorbis",
    "flac": "flac",
}
_PRESET_CRF = {"high": 18, "balanced": 23, "small": 30}
_PRESET_AUDIO_BITRATE = {"high": 192, "balanced": 128, "small": 96}
_PRESET_VALUES = ("original", "high", "balanced", "small", "custom")

OPTIONS: tuple[Setting, ...] = (
    Setting(
        "format", Kind.CHOICE, "mp4", "Output format",
        "Container for the result. GIF creates an animation and has no audio.",
        choices=VIDEO_FORMATS, group="Output",
    ),
    Setting(
        "preset", Kind.CHOICE, "balanced", "Quality preset",
        "Original copies streams; the other presets re-encode. Custom exposes encoder controls.",
        choices=_PRESET_VALUES, group="Quality",
        visible_if={"format": ("mp4", "mkv", "avi", "mov", "webm")},
        choice_labels={
            "original": "Original (stream copy)",
            "high": "High quality",
            "balanced": "Balanced",
            "small": "Small file",
            "custom": "Custom",
        },
    ),
    Setting(
        "resolution", Kind.CHOICE, "original", "Resolution",
        "Height-based resize preserves aspect ratio. Lower resolutions make GIF files smaller too.",
        choices=_RESOLUTIONS,
        choice_labels={**{value: f"{value}p" for value in _RESOLUTIONS[1:-1]}, "original": "Original size", "custom": "Custom"},
        group="Video",
    ),
    Setting("custom.width", Kind.INT, 1280, "Maximum width", "0 = use the automatic width.", minimum=0, maximum=16384, unit="px", group="Video", visible_if={"resolution": ("custom",)}),
    Setting("custom.height", Kind.INT, 720, "Maximum height", "0 = use the automatic height.", minimum=0, maximum=16384, unit="px", group="Video", visible_if={"resolution": ("custom",)}),
    Setting("fps", Kind.FLOAT, 0.0, "Frame rate", "0 keeps the source rate (GIF defaults to 12 fps). Lower rates reduce GIF size.", minimum=0, maximum=240, unit="fps", group="Video"),
    Setting(
        "gif.colors", Kind.INT, 256, "GIF palette colours",
        "Maximum colours in the GIF palette. Fewer colours reduce file size, with some loss of colour detail.",
        minimum=2, maximum=256, group="GIF", visible_if={"format": ("gif",)},
    ),
    Setting(
        "gif.dither", Kind.CHOICE, "sierra2_4a", "GIF dithering",
        "No dithering often creates smaller files; dithering can make gradients look smoother.",
        choices=("none", "bayer", "sierra2_4a"), group="GIF", visible_if={"format": ("gif",)},
    ),
    Setting(
        "rotate", Kind.CHOICE, "0", "Rotate",
        "Additional rotation applied clockwise to the displayed video.",
        choices=("0", "90", "180", "270"), group="Video",
        choice_labels={"0": "No rotation", "90": "90°", "180": "180°", "270": "270°"},
    ),
    Setting(
        "trim.start", Kind.FLOAT, 0.0, "Start time", "Seconds from the beginning of the source.",
        minimum=0, maximum=864000, unit="s", group="Trim",
    ),
    Setting(
        "trim.end", Kind.FLOAT, 0.0, "End time", "0 uses the end of the source.",
        minimum=0, maximum=864000, unit="s", group="Trim",
    ),
    Setting(
        "video.codec", Kind.CHOICE, "auto", "Video codec",
        "Auto selects a codec suitable for the chosen container.",
        choices=("auto", "copy", "h264", "hevc", "av1", "vp9", "mpeg4"), advanced=True, group="Video",
        visible_if={"format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "video.crf", Kind.INT, 23, "Quality (CRF)", "Lower values preserve more detail; ignored when using a bitrate.",
        minimum=0, maximum=51, advanced=True, group="Video",
        visible_if={"preset": ("custom",), "format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "video.bitrate_kbps", Kind.INT, 0, "Video bitrate", "0 uses the quality value (CRF).",
        minimum=0, maximum=200_000, unit="kb/s", advanced=True, group="Video",
        visible_if={"preset": ("custom",), "format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "video.encoder_preset", Kind.CHOICE, "medium", "Encoder speed",
        "Slower presets can improve compression efficiency.",
        choices=("ultrafast", "fast", "medium", "slow"), advanced=True, group="Video",
        visible_if={"preset": ("custom",), "format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "audio.codec", Kind.CHOICE, "auto", "Audio codec",
        "Auto selects AAC for MP4/MOV, Opus for WebM and MP3 for AVI.",
        choices=("auto", "copy", "aac", "mp3", "opus", "vorbis", "flac", "none"), group="Audio",
        visible_if={"format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "audio.stream", Kind.INT, -1, "Audio stream",
        "-1 keeps all audio streams; 0 selects the first, 1 the second, and so on.",
        minimum=-1, maximum=15, advanced=True, group="Audio",
        visible_if={"format": ("mp4", "mkv", "avi", "mov", "webm")},
    ),
    Setting(
        "audio.bitrate_kbps", Kind.INT, 128, "Audio bitrate", "Used for lossy audio codecs.",
        minimum=32, maximum=512, unit="kb/s", advanced=True, group="Audio",
        visible_if={"format": ("mp4", "mkv", "avi", "mov", "webm"), "preset": ("custom",)},
    ),
    Setting(
        "hardware.decode", Kind.CHOICE, "none", "Hardware decoding",
        "Auto asks FFmpeg to use a supported hardware decoder; encoding remains controlled by Video codec.",
        choices=("none", "auto"), advanced=True, group="Execution",
    ),
    Setting(
        "metadata.preserve", Kind.BOOL, True, "Preserve metadata",
        "Copy container metadata and chapters when the destination supports them.",
        advanced=True, group="Metadata",
    ),
    *output_settings(),
)


def _video_codec(options: Mapping[str, Any]) -> str:
    if options["format"] == "gif":
        return "gif"
    if options["preset"] == "original":
        return "copy"
    codec = str(options["video.codec"])
    if codec != "auto":
        return codec
    return {"webm": "vp9", "avi": "mpeg4"}.get(str(options["format"]), "h264")


def _audio_codec(options: Mapping[str, Any]) -> str:
    if options["format"] == "gif" or options["audio.codec"] == "none":
        return "none"
    if options["preset"] == "original":
        return "copy"
    codec = str(options["audio.codec"])
    if codec != "auto":
        return codec
    return {"webm": "opus", "avi": "mp3"}.get(str(options["format"]), "aac")


def _filters(options: Mapping[str, Any]) -> list[str]:
    filters: list[str] = []
    resolution = str(options["resolution"])
    if resolution == "custom":
        width, height = int(options["custom.width"]), int(options["custom.height"])
        if width and height:
            filters.append(
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2"
            )
        elif width:
            filters.append(f"scale={width}:-2")
        elif height:
            filters.append(f"scale=-2:{height}")
    elif resolution != "original":
        filters.append(f"scale=-2:{resolution}")
    fps = float(options["fps"])
    if fps > 0:
        filters.append(f"fps={fps:g}")
    rotation = str(options["rotate"])
    if rotation == "90":
        filters.append("transpose=clock")
    elif rotation == "180":
        filters.extend(("hflip", "vflip"))
    elif rotation == "270":
        filters.append("transpose=cclock")
    return filters


def _time_range(options: Mapping[str, Any], info: MediaInfo) -> tuple[float, float, float]:
    start = parse_seconds(options["trim.start"], "Start time")
    end = parse_seconds(options["trim.end"], "End time")
    duration = info.video_duration or info.duration
    if duration > 0:
        if start >= duration:
            raise ToolError("Start time is beyond the end of the video")
        if end > 0 and end > duration:
            raise ToolError("End time is beyond the end of the video")
    if end > 0 and end <= start:
        raise ToolError("End time must be later than start time")
    total = max(0.0, (end or duration) - start) if duration > 0 or end > 0 else 0.0
    return start, end, total


@register_tool
class VideoConverter(BatchTool):
    """Convert video containers and adjust common video/audio encoding settings."""

    id = "video.converter"
    name = "Video Converter"
    description = "Convert video formats, trim, resize, change codecs and frame rate, or remove/select audio streams."
    category = Category.VIDEO
    icon = "film"
    keywords = ("video", "convert", "mp4", "mkv", "avi", "mov", "webm", "gif", "compress", "codec", "trim", "fps")
    config_domain = "video"
    config_section = "converter"
    config_title = "Video tools"
    requires = ("ffmpeg",)
    options = OPTIONS
    input_extensions = VIDEO_EXTENSIONS | {"gif"}
    file_hint = "Drop videos (MP4, MKV, MOV, WebM, AVI ...) or folders of videos"
    order = 20

    def check_options(self, options: Mapping[str, Any]) -> None:
        if options["resolution"] == "custom" and not (options["custom.width"] or options["custom.height"]):
            raise ToolError("Set a custom width or height", hint="Use 0 for the dimension calculated from the aspect ratio.")
        filters = _filters(options)
        if _video_codec(options) == "copy" and filters:
            raise ToolError("Stream copy cannot resize, rotate or change frame rate", hint="Choose a re-encoding preset or remove those changes.")
        if options["preset"] == "original" and options["format"] != "gif" and (options["trim.start"] or options["trim.end"]):
            raise ToolError("Trimming requires re-encoding for accurate cuts", hint="Choose a quality preset or Custom.")
        if options["format"] == "webm" and _video_codec(options) not in {"vp9", "av1", "copy"}:
            raise ToolError("WebM supports VP9 or AV1 video", hint="Choose a compatible codec or set Video codec to Auto.")
        if options["format"] == "gif" and _video_codec(options) not in {"gif", "copy"}:
            raise ToolError("GIF output does not use a selectable video codec")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        if item.source is None:
            raise ToolError("No input file")
        source = item.source
        config = FFmpegConfig.from_services(ctx.services)
        info = probe(source, config, control=ctx.control)
        video_stream = info.video
        if video_stream is None:
            raise ToolError(f"{source.name} has no video stream")
        audio_codec = _audio_codec(options)
        audio_index = int(options["audio.stream"])
        if audio_codec != "none" and audio_index >= 0:
            stream_index(info.audio_streams, audio_index, "audio")
        start, end, duration = _time_range(options, info)
        extension = str(options["format"])
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
        )
        codec = _video_codec(options)
        fields = {"format": extension, "codec": codec, "width": video_stream.display_size[0], "height": video_stream.display_size[1]}

        with planner.plan(source, extension, fields, base_dir=item.base_dir, index=int(item.extra.get("index", 1))) as target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")

            def command(output: Path) -> list[str]:
                argv = config.command() + ["-y"]
                if options["hardware.decode"] == "auto":
                    argv.extend(("-hwaccel", "auto"))
                if start > 0:
                    argv.extend(("-ss", seconds_arg(start)))
                argv.extend(config.decode_args())
                argv.extend(("-i", path_arg(source)))
                if end > 0:
                    argv.extend(("-t", seconds_arg(end - start)))
                elif duration > 0:
                    argv.extend(("-t", seconds_arg(duration)))
                if options["metadata.preserve"]:
                    argv.extend(("-map_metadata", "0", "-map_chapters", "0"))
                else:
                    argv.extend(("-map_metadata", "-1", "-map_chapters", "-1"))
                if extension == "gif":
                    filters = _filters(options)
                    if not any(part.startswith("fps=") for part in filters):
                        filters.insert(0, "fps=12")
                    chain = ",".join(filters) or "null"
                    filter_graph = (
                        f"[0:{video_stream.index}]{chain},split[a][b];"
                        f"[a]palettegen=max_colors={int(options['gif.colors'])}[p];"
                        f"[b][p]paletteuse=dither={options['gif.dither']}[vout]"
                    )
                    argv.extend((
                        "-filter_complex",
                        filter_graph,
                        "-map", "[vout]", "-an", "-loop", "0",
                    ))
                else:
                    argv.extend(("-map", f"0:{video_stream.index}?"))
                    if audio_codec != "none" and audio_index < 0:
                        argv.extend(("-map", "0:a?"))
                    elif audio_codec != "none":
                        argv.extend(("-map", f"0:a:{audio_index}?"))
                    filters = _filters(options)
                    if filters:
                        argv.extend(("-vf", ",".join(filters)))
                    if codec == "copy":
                        argv.extend(("-c:v", "copy"))
                    else:
                        encoder = _VIDEO_ENCODERS[codec]
                        argv.extend(("-c:v", encoder))
                        if options["preset"] == "custom":
                            quality = int(options["video.crf"])
                            bitrate = int(options["video.bitrate_kbps"])
                            if bitrate > 0:
                                argv.extend(("-b:v", f"{bitrate}k"))
                            elif codec == "mpeg4":
                                argv.extend(("-q:v", str(max(2, min(31, round(2 + quality * 29 / 51))))))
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
                            if codec == "mpeg4":
                                mpeg4_quality = {"high": 2, "balanced": 4, "small": 8}[str(options["preset"])]
                                argv.extend(("-q:v", str(mpeg4_quality)))
                            else:
                                argv.extend(("-crf", str(_PRESET_CRF[str(options["preset"])])))
                            if codec == "vp9":
                                argv.extend(("-b:v", "0"))
                            if codec in {"h264", "hevc"}:
                                argv.extend(("-preset", "medium"))
                    if audio_codec == "none":
                        argv.append("-an")
                    elif audio_codec == "copy":
                        argv.extend(("-c:a", "copy"))
                    else:
                        argv.extend(("-c:a", _AUDIO_ENCODERS[audio_codec]))
                        if audio_codec in {"aac", "mp3", "opus", "vorbis"}:
                            bitrate = int(options["audio.bitrate_kbps"])
                            if options["preset"] != "custom":
                                bitrate = _PRESET_AUDIO_BITRATE.get(str(options["preset"]), bitrate)
                            argv.extend(("-b:a", f"{bitrate}k"))
                    if int(config.threads) > 0:
                        argv.extend(("-threads", str(config.threads)))
                    if extension in {"mp4", "mov"}:
                        argv.extend(("-movflags", "+faststart"))
                argv.extend(config.output_args)
                argv.extend(("-f", "gif") if extension == "gif" else ())
                argv.append(path_arg(output))
                return argv

            output = convert_to_target(
                config,
                target,
                command,
                duration=duration,
                control=ctx.control,
                progress=ctx.progress,
                log=ctx.log,
            )
        size = output.stat().st_size
        message = f"{video_stream.codec_label} · {human_size(size)}"
        ctx.log(f"{source.name}: wrote {output.name} ({message})")
        return ItemResult(
            outputs=[output],
            message=message,
            meta={
                "format": extension,
                "duration": duration,
                "input_codec": video_stream.codec,
                "output_codec": codec,
                "size": size,
            },
        )
