"""FFmpeg-backed audio converter and video audio extractor."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.formatting import human_size
from app.core.naming import OutputPlanner
from app.engines.ffmpeg_engine import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, FFmpegConfig, probe
from app.engines.media_conversion import convert_to_target, parse_seconds, progress_duration, seconds_arg, stream_index
from app.engines.process import path_arg
from app.tools.base import BatchTool, Category, ItemResult, RunContext, WorkItem, output_settings, register_tool

AUDIO_FORMATS = ("mp3", "wav", "flac", "aac", "ogg", "opus", "m4a")
_AUDIO_ENCODERS = {
    "mp3": "libmp3lame",
    "wav": "pcm_s16le",
    "flac": "flac",
    "aac": "aac",
    "ogg": "libvorbis",
    "opus": "libopus",
    "m4a": "aac",
}
_LOSSY_FORMATS = ("mp3", "aac", "ogg", "opus", "m4a")
_PRESET_BITRATE = {"high": 192, "balanced": 128, "small": 96}

OPTIONS: tuple[Setting, ...] = (
    Setting(
        "format", Kind.CHOICE, "mp3", "Output format",
        "Audio is extracted from video inputs or converted from audio files.",
        choices=AUDIO_FORMATS, group="Output",
    ),
    Setting(
        "preset", Kind.CHOICE, "balanced", "Quality preset",
        "High, balanced and small select common lossy bitrates. Custom uses the controls below.",
        choices=("high", "balanced", "small", "custom"), group="Quality",
    ),
    Setting(
        "bitrate_kbps", Kind.INT, 128, "Bitrate", "Used by MP3, AAC, Ogg, Opus and M4A.",
        minimum=32, maximum=512, unit="kb/s", group="Quality",
        visible_if={"preset": ("custom",), "format": _LOSSY_FORMATS},
    ),
    Setting(
        "sample_rate", Kind.CHOICE, "original", "Sample rate",
        "Original keeps the source rate.",
        choices=("original", "22050", "44100", "48000", "96000"), group="Audio",
    ),
    Setting(
        "channels", Kind.CHOICE, "original", "Channels",
        "Convert to mono or stereo, or keep the source channel count.",
        choices=("original", "mono", "stereo"), group="Audio",
    ),
    Setting(
        "stream", Kind.INT, 0, "Audio stream",
        "Zero-based audio stream number in the source. 0 selects the first audio track.",
        minimum=0, maximum=15, advanced=True, group="Audio",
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
        "normalize", Kind.BOOL, False, "Normalize loudness",
        "Apply FFmpeg loudness normalization (slower; requires decoding).",
        group="Audio",
    ),
    Setting(
        "metadata.preserve", Kind.BOOL, True, "Preserve metadata",
        "Copy tags when the output container supports them.",
        advanced=True, group="Metadata",
    ),
    *output_settings(),
)


@register_tool
class AudioConverter(BatchTool):
    """Convert common audio formats and extract audio tracks from video."""

    id = "audio.converter"
    name = "Audio Converter"
    description = "Convert audio formats, trim, normalize loudness, change sample rate, or extract a selected track from video."
    category = Category.AUDIO
    icon = "audio"
    keywords = ("audio", "convert", "mp3", "wav", "flac", "aac", "ogg", "opus", "extract", "normalize", "trim")
    config_domain = "audio"
    config_section = "converter"
    config_title = "Audio tools"
    requires = ("ffmpeg",)
    options = OPTIONS
    input_extensions = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
    file_hint = "Drop audio files (MP3, WAV, FLAC ...) or videos to extract their audio"
    order = 10

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        if item.source is None:
            raise ToolError("No input file")
        source = item.source
        config = FFmpegConfig.from_services(ctx.services)
        info = probe(source, config, control=ctx.control)
        if not info.audio_streams:
            raise ToolError(f"{source.name} has no audio stream")
        audio_index = stream_index(info.audio_streams, int(options["stream"]), "audio")
        start = parse_seconds(options["trim.start"], "Start time")
        end = parse_seconds(options["trim.end"], "End time")
        duration = info.duration
        if duration > 0 and start >= duration:
            raise ToolError("Start time is beyond the end of the audio")
        if duration > 0 and end > duration:
            raise ToolError("End time is beyond the end of the audio")
        if end > 0 and end <= start:
            raise ToolError("End time must be later than start time")
        segment = progress_duration(duration, start, end)

        extension = str(options["format"])
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
        )
        codec = _AUDIO_ENCODERS[extension]
        fields = {"format": extension, "codec": codec}
        with planner.plan(source, extension, fields, base_dir=item.base_dir, index=int(item.extra.get("index", 1))) as target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")

            def command(output: Path) -> list[str]:
                argv = config.command() + ["-y"]
                if start > 0:
                    argv.extend(("-ss", seconds_arg(start)))
                argv.extend(config.decode_args())
                argv.extend(("-i", path_arg(source)))
                if end > 0:
                    argv.extend(("-t", seconds_arg(end - start)))
                elif segment > 0:
                    argv.extend(("-t", seconds_arg(segment)))
                argv.extend(("-map", f"0:a:{audio_index}?", "-vn", "-sn", "-dn"))
                argv.extend(("-c:a", codec))
                if extension in _LOSSY_FORMATS:
                    bitrate = int(options["bitrate_kbps"])
                    if options["preset"] != "custom":
                        bitrate = _PRESET_BITRATE[str(options["preset"])]
                    argv.extend(("-b:a", f"{bitrate}k"))
                sample_rate = str(options["sample_rate"])
                if sample_rate != "original":
                    argv.extend(("-ar", sample_rate))
                channels = str(options["channels"])
                if channels != "original":
                    argv.extend(("-ac", "1" if channels == "mono" else "2"))
                if options["normalize"]:
                    argv.extend(("-af", "loudnorm=I=-16:TP=-1.5:LRA=11"))
                if options["metadata.preserve"]:
                    argv.extend(("-map_metadata", "0"))
                else:
                    argv.extend(("-map_metadata", "-1"))
                if config.threads > 0:
                    argv.extend(("-threads", str(config.threads)))
                argv.extend(config.output_args)
                argv.append(path_arg(output))
                return argv

            output = convert_to_target(
                config,
                target,
                command,
                duration=segment,
                control=ctx.control,
                progress=ctx.progress,
                log=ctx.log,
            )
        size = output.stat().st_size
        message = f"{info.audio_streams[audio_index].codec_label} · {human_size(size)}"
        ctx.log(f"{source.name}: wrote {output.name} ({message})")
        return ItemResult(
            outputs=[output],
            message=message,
            meta={
                "format": extension,
                "duration": segment,
                "input_codec": info.audio_streams[audio_index].codec,
                "output_codec": codec,
                "size": size,
                "extracted_from_video": info.has_video,
            },
        )
