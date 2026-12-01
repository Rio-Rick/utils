"""Audio metadata, merging, waveform and spectrogram tools."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import ImageColor

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.naming import OutputPlanner, guard_output_sources
from app.engines.ffmpeg_engine import AUDIO_EXTENSIONS, FFmpegConfig, MediaInfo, probe
from app.engines.media_conversion import convert_to_target, stream_index
from app.engines.process import path_arg
from app.tools.audio.converter import (
    _AUDIO_ENCODERS,
    _LOSSY_FORMATS,
    _PRESET_BITRATE,
    AUDIO_FORMATS,
)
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
from app.tools.output import write_json_target


def _report_target(options: Mapping[str, Any], ctx: RunContext, item: WorkItem, suffix: str):
    source = item.source
    planner = OutputPlanner.from_options(
        options,
        fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
    )
    return planner.plan(
        source,
        "json",
        {"name": f"{source.stem}_{suffix}" if source is not None else suffix},
        base_dir=item.base_dir,
        index=int(item.extra.get("index", 1)),
    )


@register_tool
class AudioMetadataViewer(BatchTool):
    """Export container and audio-stream metadata from FFprobe."""

    id = "audio.metadata"
    name = "Audio Metadata Viewer"
    description = "Inspect audio formats, duration, bitrate, stream layout and tags."
    category = Category.AUDIO
    icon = "info"
    keywords = ("audio", "metadata", "tags", "codec", "inspect")
    config_domain = "audio"
    config_section = "metadata"
    config_title = "Audio tools"
    requires = ("ffmpeg",)
    input_extensions = AUDIO_EXTENSIONS
    options = (
        Setting("include_tags", Kind.BOOL, True, "Include metadata tags", group="Metadata"),
        *output_settings(),
    )
    order = 20

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No audio file")
        info = probe(source, FFmpegConfig.from_services(ctx.services), control=ctx.control)
        audio_streams = info.audio_streams
        if not audio_streams:
            raise ToolError(f"{source.name} has no audio stream")
        record: dict[str, Any] = {
            "file": source.name,
            "container": info.format_long or info.format_name,
            "duration_seconds": round(info.duration, 6),
            "size_bytes": info.size,
            "bitrate_bps": info.bit_rate,
            "metadata_source": info.source,
            "streams": [
                {
                    "index": stream.index,
                    "codec": stream.codec,
                    "profile": stream.profile,
                    "duration_seconds": round(stream.duration, 6),
                    "bitrate_bps": stream.bit_rate,
                    "sample_rate_hz": stream.sample_rate,
                    "channels": stream.channels,
                    "channel_layout": stream.channel_layout,
                    "language": stream.language,
                    "title": stream.title,
                }
                for stream in audio_streams
            ],
        }
        if options["include_tags"]:
            record["tags"] = dict(info.tags)
        target = _report_target(options, ctx, item, "audio_metadata")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=f"{len(audio_streams)} audio stream(s) · {info.duration:.2f} s")


@register_tool
class AudioMerger(BatchTool):
    """Concatenate multiple audio files in the selected order."""

    id = "audio.merger"
    name = "Audio Merger"
    description = "Join selected audio files into one track, normalizing stream layout for reliable concatenation."
    category = Category.AUDIO
    icon = "merge"
    keywords = ("audio", "merge", "join", "concat", "combine")
    config_domain = "audio"
    config_section = "merger"
    config_title = "Audio tools"
    requires = ("ffmpeg",)
    input_mode = InputMode.MERGE
    input_extensions = AUDIO_EXTENSIONS
    options = (
        Setting("format", Kind.CHOICE, "mp3", "Output format", choices=AUDIO_FORMATS, group="Output"),
        Setting("preset", Kind.CHOICE, "balanced", "Quality preset", choices=("high", "balanced", "small", "custom"), group="Quality"),
        Setting("bitrate_kbps", Kind.INT, 128, "Bitrate", minimum=32, maximum=512, unit="kb/s", group="Quality", visible_if={"preset": ("custom",), "format": _LOSSY_FORMATS}),
        Setting("sample_rate", Kind.CHOICE, "original", "Sample rate", choices=("original", "22050", "44100", "48000", "96000"), group="Audio"),
        Setting("channels", Kind.CHOICE, "stereo", "Channels", choices=("original", "mono", "stereo"), group="Audio"),
        Setting("normalize", Kind.BOOL, False, "Normalize loudness", group="Audio"),
        *output_settings(),
    )
    order = 30

    def check_options(self, options: Mapping[str, Any]) -> None:
        if str(options["format"]) not in _AUDIO_ENCODERS:
            raise ToolError("Choose a supported audio format")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) < 2:
            raise ToolError("Select at least two audio files to merge")
        if len(sources) > 64:
            raise ToolError("Too many files to merge", hint="Merge at most 64 audio files in one job.")
        config = FFmpegConfig.from_services(ctx.services)
        infos: list[MediaInfo] = []
        for source in sources:
            info = probe(source, config, control=ctx.control)
            if not info.audio_streams:
                raise ToolError(f"{source.name} has no audio stream")
            infos.append(info)

        first_stream = infos[0].audio_streams[0]
        sample_rate = int(options["sample_rate"]) if options["sample_rate"] != "original" else first_stream.sample_rate or 44100
        if options["channels"] == "mono":
            channels, layout = 1, "mono"
        elif options["channels"] == "stereo":
            channels, layout = 2, "stereo"
        else:
            channels = first_stream.channels if 1 <= first_stream.channels <= 8 else 2
            layout = {1: "mono", 2: "stereo", 3: "2.1", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}[channels]

        filters = [
            f"[{index}:a:0]aresample={sample_rate},"
            f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts={layout}[a{index}]"
            for index in range(len(sources))
        ]
        joined = "".join(f"[a{index}]" for index in range(len(sources)))
        graph = ";".join((*filters, f"{joined}concat=n={len(sources)}:v=0:a=1[merged]"))
        mapped = "[merged]"
        if options["normalize"]:
            graph += ";[merged]loudnorm=I=-16:TP=-1.5:LRA=11[normalized]"
            mapped = "[normalized]"

        extension = str(options["format"])
        codec = _AUDIO_ENCODERS[extension]
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
        )
        total_duration = sum(info.duration for info in infos)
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
                argv.extend(("-filter_complex", graph, "-map", mapped, "-vn", "-sn", "-dn", "-c:a", codec))
                if extension in _LOSSY_FORMATS:
                    bitrate = int(options["bitrate_kbps"])
                    if options["preset"] != "custom":
                        bitrate = _PRESET_BITRATE[str(options["preset"])]
                    argv.extend(("-b:a", f"{bitrate}k"))
                argv.extend(("-ar", str(sample_rate), "-ac", str(channels), "-map_metadata", "0"))
                if config.threads > 0:
                    argv.extend(("-threads", str(config.threads)))
                argv.extend(config.output_args)
                argv.append(path_arg(output))
                return argv

            output = convert_to_target(
                config,
                target,
                command,
                duration=total_duration,
                control=ctx.control,
                progress=ctx.progress,
                log=ctx.log,
            )
        return ItemResult(
            outputs=[output],
            message=f"{len(sources)} files merged · {sample_rate} Hz · {layout}",
            meta={"inputs": len(sources), "duration": total_duration, "format": extension, "sample_rate": sample_rate, "channels": channels},
        )


class _AudioGraphic(BatchTool):
    """Common bounded FFmpeg-to-PNG path for waveform and spectrogram images."""

    category = Category.AUDIO
    requires = ("ffmpeg",)
    input_extensions = AUDIO_EXTENSIONS
    options = (
        Setting("width", Kind.INT, 1280, "Image width", minimum=128, maximum=4096, unit="px", group="Image"),
        Setting("height", Kind.INT, 360, "Image height", minimum=64, maximum=4096, unit="px", group="Image"),
        Setting("stream", Kind.INT, 0, "Audio stream", minimum=0, maximum=15, advanced=True, group="Audio"),
        *output_settings(),
    )
    output_suffix = "audio"

    def filter_expression(self, options: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No audio file")
        config = FFmpegConfig.from_services(ctx.services)
        info = probe(source, config, control=ctx.control)
        if not info.audio_streams:
            raise ToolError(f"{source.name} has no audio stream")
        audio_index = stream_index(info.audio_streams, int(options["stream"]), "audio")
        width, height = int(options["width"]), int(options["height"])
        if width * height > 16_000_000:
            raise ToolError("The requested image is too large", hint="Use a width and height whose product is at most 16 million pixels.")
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
        )
        with planner.plan(
            source,
            "png",
            {"name": f"{source.stem}_{self.output_suffix}", "format": "png", "width": width, "height": height},
            base_dir=item.base_dir,
            index=int(item.extra.get("index", 1)),
        ) as target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")

            def command(output: Path) -> list[str]:
                graph = f"[0:a:{audio_index}]{self.filter_expression(options)}[visual]"
                return [
                    *config.command(),
                    "-y",
                    *config.decode_args(),
                    "-i",
                    path_arg(source),
                    "-filter_complex",
                    graph,
                    "-map",
                    "[visual]",
                    "-frames:v",
                    "1",
                    "-an",
                    "-sn",
                    "-dn",
                    "-c:v",
                    "png",
                    "-f",
                    "image2",
                    *config.output_args,
                    path_arg(output),
                ]

            output = convert_to_target(
                config,
                target,
                command,
                duration=info.audio_streams[audio_index].duration or info.duration,
                control=ctx.control,
                progress=ctx.progress,
                log=ctx.log,
            )
        return ItemResult(outputs=[output], message=f"{width}×{height} PNG generated", meta={"width": width, "height": height})


@register_tool
class WaveformImage(_AudioGraphic):
    """Render a compact waveform picture from an audio stream."""

    id = "audio.waveform"
    name = "Audio Waveform"
    description = "Render an audio waveform image with configurable size, colour, scale and drawing style."
    icon = "waveform"
    keywords = ("audio", "waveform", "visualize", "image")
    config_domain = "audio"
    config_section = "waveform"
    config_title = "Audio tools"
    options = (
        *_AudioGraphic.options[:2],
        Setting("color", Kind.COLOR, "#6c8cff", "Wave colour", group="Appearance"),
        Setting("draw", Kind.CHOICE, "scale", "Drawing style", choices=("scale", "full"), group="Appearance"),
        Setting("scale", Kind.CHOICE, "lin", "Amplitude scale", choices=("lin", "sqrt", "cbrt", "log"), group="Appearance"),
        *_AudioGraphic.options[2:],
    )
    output_suffix = "waveform"
    order = 40

    def filter_expression(self, options: Mapping[str, Any]) -> str:
        try:
            red, green, blue = ImageColor.getrgb(str(options["color"]))[:3]
        except ValueError as exc:
            raise ToolError("Invalid waveform colour", hint="Use a HEX colour such as #6c8cff.") from exc
        color = f"0x{red:02x}{green:02x}{blue:02x}"
        return (
            f"showwavespic=s={int(options['width'])}x{int(options['height'])}:"
            f"colors={color}:draw={options['draw']}:scale={options['scale']}"
        )


@register_tool
class SpectrogramImage(_AudioGraphic):
    """Render a frequency spectrogram from an audio stream."""

    id = "audio.spectrogram"
    name = "Audio Spectrogram"
    description = "Render a frequency spectrogram image using FFmpeg's logarithmic spectrum renderer."
    icon = "spectrum"
    keywords = ("audio", "spectrogram", "spectrum", "frequency", "visualize")
    config_domain = "audio"
    config_section = "spectrogram"
    config_title = "Audio tools"
    options = (
        *_AudioGraphic.options[:2],
        Setting("color", Kind.CHOICE, "intensity", "Colour map", choices=("intensity", "rainbow", "magma", "viridis", "plasma", "fire"), group="Appearance"),
        Setting("frequency_scale", Kind.CHOICE, "log", "Frequency scale", choices=("lin", "log"), group="Appearance"),
        Setting("scale", Kind.CHOICE, "log", "Power scale", choices=("lin", "sqrt", "cbrt", "log"), group="Appearance"),
        Setting("gain", Kind.FLOAT, 1.0, "Gain", "Adjust spectrum brightness.", minimum=0, maximum=8, group="Appearance"),
        *_AudioGraphic.options[2:],
    )
    output_suffix = "spectrogram"
    order = 50

    def filter_expression(self, options: Mapping[str, Any]) -> str:
        return (
            f"showspectrumpic=s={int(options['width'])}x{int(options['height'])}:"
            f"color={options['color']}:fscale={options['frequency_scale']}:"
            f"scale={options['scale']}:gain={float(options['gain']):g}:legend=disabled"
        )
