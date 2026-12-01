"""Privacy-focused image metadata removal."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.engines import image_engine
from app.engines.image_engine import ConvertSettings, probe_image
from app.tools.base import (
    BatchTool,
    Category,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
)
from app.tools.image.common import image_target


@register_tool
class ImageMetadataRemover(BatchTool):
    """Remove EXIF or all non-colour-profile metadata from each image."""

    id = "image.remove_metadata"
    name = "Remove Image Metadata"
    description = "Strip location data or all metadata from an image. JPEGs are re-encoded at the selected quality."
    category = Category.IMAGE
    icon = "shield"
    keywords = ("image", "exif", "metadata", "gps", "privacy", "remove")
    config_domain = "image"
    config_section = "remove_metadata"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = image_engine.input_extensions()
    options = (
        Setting("mode", Kind.CHOICE, "all", "Remove", choices=("all", "gps"), choice_labels={"all": "All metadata", "gps": "GPS coordinates only"}, group="Privacy"),
        Setting("quality", Kind.INT, 95, "JPEG quality", minimum=1, maximum=100, unit="%", group="Output"),
        Setting("keep_color_profile", Kind.BOOL, True, "Keep colour profile", "Preserves the ICC profile while removing other metadata.", group="Output"),
        *output_settings(),
    )
    order = 160

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        info = probe_image(source)
        if info is None:
            raise ToolError(f"{source.name} is not a supported image")
        fmt = image_engine.resolve_format_key("same", info.format)
        format_info = image_engine.OUTPUT_FORMATS.get(fmt)
        if format_info is None or not image_engine.format_available(fmt):
            raise ToolError(f"Cannot write {info.format} on this system", hint="Choose an image format supported by Pillow.")
        target = image_target(options, ctx.services, item, format_info.extension, name=f"{source.stem}_clean")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            settings = ConvertSettings(
                format=fmt,
                quality=int(options["quality"]),
                preserve_metadata=str(options["mode"]) == "gps",
                keep_icc=bool(options["keep_color_profile"]),
                strip_gps=True,
                max_pixels=int(ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0),
            )
            result = image_engine.convert_image(
                source,
                target.path,
                settings,
                control=ctx.control,
                progress=ctx.progress,
                locate=ctx.services.deps.path,
                env=ctx.services.deps.environment() or None,
            )
        return ItemResult(
            outputs=[result.output],
            message=f"Metadata removed · {result.output_format} · {result.output_dimensions[0]}×{result.output_dimensions[1]}",
            meta={"format": result.output_format, "input_size": result.input_size, "output_size": result.output_size},
        )
