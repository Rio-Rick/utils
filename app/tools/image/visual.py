"""Image comparison, palette extraction and watermark tools."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFont, ImageOps, ImageStat

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.engines import image_engine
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
from app.tools.image.common import image_target, load_image, save_image
from app.tools.output import write_json_target

_IMAGE_INPUTS = image_engine.input_extensions()
_IMAGE_FORMATS = tuple(image_engine.OUTPUT_FORMATS)


def _available_image_formats() -> tuple[str, ...]:
    return tuple(fmt for fmt in _IMAGE_FORMATS if image_engine.format_available(fmt))


def _rgb_color(value: Any) -> tuple[int, int, int]:
    try:
        return ImageColor.getrgb(str(value))[:3]
    except ValueError as exc:
        raise ToolError("Invalid background colour", hint="Use a HEX colour such as #ffffff.") from exc


def _bounded_rgb(image: Image.Image, max_dimension: int, background: tuple[int, int, int]) -> Image.Image:
    rgba = image.convert("RGBA")
    if max(rgba.size) > max_dimension:
        resized = ImageOps.contain(rgba, (max_dimension, max_dimension), method=Image.Resampling.LANCZOS)
        rgba.close()
        rgba = resized
    rgb = Image.new("RGB", rgba.size, background)
    alpha = rgba.getchannel("A")
    try:
        rgb.paste(rgba, mask=alpha)
    finally:
        alpha.close()
        rgba.close()
    return rgb


@register_tool
class ImageComparison(BatchTool):
    """Create a side-by-side, blended or difference view for two images."""

    id = "image.comparison"
    name = "Image Comparison"
    description = "Compare two images side by side, as an overlay, or with a pixel-difference view."
    category = Category.IMAGE
    icon = "compare"
    keywords = ("image", "compare", "difference", "overlay", "side by side")
    config_domain = "image"
    config_section = "comparison"
    config_title = "Image tools"
    requires = ("pillow",)
    input_mode = InputMode.MERGE
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting(
            "mode",
            Kind.CHOICE,
            "side_by_side",
            "Comparison view",
            choices=("side_by_side", "overlay", "difference"),
            choice_labels={"side_by_side": "Side by side", "overlay": "50% overlay", "difference": "Pixel difference"},
            group="Comparison",
        ),
        Setting("max_dimension", Kind.INT, 2048, "Maximum image dimension", "Large images are scaled down before comparison.", minimum=128, maximum=4096, unit="px", group="Comparison"),
        Setting("gap", Kind.INT, 24, "Gap", minimum=0, maximum=256, unit="px", group="Comparison", visible_if={"mode": ("side_by_side",)}),
        Setting("difference_threshold", Kind.INT, 0, "Difference threshold", "Pixels at or below this grayscale difference are counted as unchanged.", minimum=0, maximum=255, group="Comparison", visible_if={"mode": ("difference",)}),
        Setting("background", Kind.COLOR, "#252b3a", "Background", "Used for transparent pixels and empty canvas areas.", group="Appearance"),
        Setting("format", Kind.CHOICE, "png", "Output format", choices=("png", "jpeg", "webp"), group="Output"),
        Setting("quality", Kind.INT, 90, "Quality", minimum=1, maximum=100, unit="%", group="Output", visible_if={"format": ("jpeg", "webp")}),
        *output_settings(),
    )
    order = 110

    @classmethod
    def available_choices(cls, key: str) -> tuple[str, ...] | None:
        if key == "format":
            return _available_image_formats()
        return None

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) != 2:
            raise ToolError("Select exactly two images to compare")
        background = _rgb_color(options["background"])
        mode = str(options["mode"])
        fmt = str(options["format"])
        format_info = image_engine.OUTPUT_FORMATS.get(fmt)
        if format_info is None or not image_engine.format_available(fmt):
            raise ToolError(f"{fmt.upper()} output is not available", hint="Install a Pillow build with that encoder.")

        with ExitStack() as stack:
            first = load_image(sources[0], ctx.services, ctx.control)
            stack.callback(first.close)
            second = load_image(sources[1], ctx.services, ctx.control)
            stack.callback(second.close)
            original_sizes = (first.size, second.size)
            max_dimension = int(options["max_dimension"])
            first_rgb = _bounded_rgb(first, max_dimension, background)
            stack.callback(first_rgb.close)
            second_rgb = _bounded_rgb(second, max_dimension, background)
            stack.callback(second_rgb.close)

            canvas_size = (max(first_rgb.width, second_rgb.width), max(first_rgb.height, second_rgb.height))
            first_aligned = Image.new("RGB", canvas_size, background)
            first_aligned.paste(first_rgb, (0, 0))
            stack.callback(first_aligned.close)
            second_aligned = Image.new("RGB", canvas_size, background)
            second_aligned.paste(second_rgb, (0, 0))
            stack.callback(second_aligned.close)

            different_pixels: int | None = None
            mean_difference: float | None = None
            if mode == "side_by_side":
                gap = int(options["gap"])
                visual = Image.new("RGB", (first_rgb.width + second_rgb.width + gap, max(first_rgb.height, second_rgb.height)), background)
                visual.paste(first_rgb, (0, 0))
                visual.paste(second_rgb, (first_rgb.width + gap, 0))
            elif mode == "overlay":
                visual = Image.blend(first_aligned, second_aligned, 0.5)
            else:
                visual = ImageChops.difference(first_aligned, second_aligned)
                grayscale = visual.convert("L")
                try:
                    histogram = grayscale.histogram()
                    threshold = int(options["difference_threshold"])
                    different_pixels = sum(histogram[threshold + 1 :])
                finally:
                    grayscale.close()
                mean_difference = sum(ImageStat.Stat(visual).mean) / 3
            stack.callback(visual.close)

            name = f"{sources[0].stem}_vs_{sources[1].stem}_comparison"
            target = image_target(options, ctx.services, item, format_info.extension, name=name)
            outputs: list[Path] = []
            skipped: list[bool] = []
            with target:
                skipped.append(target.skip)
                if target.skip:
                    outputs.append(target.path)
                else:
                    outputs.append(save_image(visual, target, ctx, format=format_info.pil, quality=int(options["quality"]), background=str(options["background"])))

            report = {
                "mode": mode,
                "images": [
                    {"file": sources[0].name, "dimensions": list(original_sizes[0])},
                    {"file": sources[1].name, "dimensions": list(original_sizes[1])},
                ],
                "comparison_dimensions": list(canvas_size),
                "different_pixels": different_pixels,
                "mean_absolute_difference": round(mean_difference, 4) if mean_difference is not None else None,
            }
            report_target = image_target(options, ctx.services, item, "json", name=f"{name}_report")
            with report_target:
                skipped.append(report_target.skip)
                if report_target.skip:
                    outputs.append(report_target.path)
                else:
                    outputs.append(write_json_target(report_target, report, ctx))

        changed = f" · {different_pixels:,} changed pixels" if different_pixels is not None else ""
        return ItemResult(outputs=outputs, message=f"{mode.replace('_', ' ').title()} comparison created{changed}", skipped=all(skipped))


@register_tool
class ImagePaletteExtractor(BatchTool):
    """Extract the most common colours from an image."""

    id = "image.palette"
    name = "Image Palette Extractor"
    description = "Extract a compact dominant-colour palette and save it as JSON."
    category = Category.IMAGE
    icon = "palette"
    keywords = ("image", "palette", "colors", "colours", "dominant", "extract")
    config_domain = "image"
    config_section = "palette"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("colors", Kind.INT, 8, "Palette colours", minimum=2, maximum=64, group="Palette"),
        Setting("max_dimension", Kind.INT, 512, "Maximum sample dimension", "The image is downscaled before palette analysis.", minimum=64, maximum=2048, unit="px", group="Palette"),
        Setting("background", Kind.COLOR, "#ffffff", "Transparency background", "Transparent pixels are composited onto this colour.", group="Palette"),
        *output_settings(),
    )
    order = 120

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        background = _rgb_color(options["background"])
        image = load_image(source, ctx.services, ctx.control)
        try:
            sample = _bounded_rgb(image, int(options["max_dimension"]), background)
        finally:
            image.close()
            sample_size = sample.size
        try:
            quantized = sample.quantize(colors=int(options["colors"]), method=Image.Quantize.MEDIANCUT)
        except (OSError, ValueError) as exc:
            sample.close()
            raise ToolError(f"Could not extract colours from {source.name}: {exc}") from exc
        sample.close()
        try:
            colors = quantized.getcolors(maxcolors=256)
            palette = quantized.getpalette()
            if colors is None or palette is None:
                raise ToolError(f"Could not read the colour palette from {source.name}")
            total = sum(count for count, _index in colors)
            ranked = sorted(colors, key=lambda pair: pair[0], reverse=True)
            extracted = []
            for count, index in ranked:
                red, green, blue = palette[index * 3 : index * 3 + 3]
                extracted.append(
                    {
                        "hex": f"#{red:02x}{green:02x}{blue:02x}",
                        "rgb": [red, green, blue],
                        "pixels": count,
                        "percent": round(100 * count / total, 2) if total else 0,
                    }
                )
        finally:
            quantized.close()
        target = image_target(options, ctx.services, item, "json", name=f"{source.stem}_palette")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, {"file": source.name, "sample_size": list(sample_size), "colors": extracted}, ctx)
        return ItemResult(outputs=[target.path], message=f"{len(extracted)} dominant colours extracted")


@register_tool
class ImageWatermark(BatchTool):
    """Place configurable text over an image."""

    id = "image.watermark"
    name = "Image Watermark"
    description = "Add a positioned, styled text watermark to each image."
    category = Category.IMAGE
    icon = "text"
    keywords = ("image", "watermark", "text", "stamp", "branding")
    config_domain = "image"
    config_section = "watermark"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("text", Kind.TEXT, "", "Watermark text", "Text drawn over each image.", group="Watermark"),
        Setting("position", Kind.CHOICE, "bottom_right", "Position", choices=("top_left", "top_right", "bottom_left", "bottom_right", "center"), group="Watermark"),
        Setting("font_size", Kind.INT, 32, "Font size", minimum=8, maximum=256, unit="px", group="Appearance"),
        Setting("font_path", Kind.FILE, "", "Font file", "Optional TrueType/OpenType font. Empty uses Pillow's built-in font.", advanced=True, group="Appearance"),
        Setting("color", Kind.COLOR, "#ffffff", "Text colour", group="Appearance"),
        Setting("opacity", Kind.INT, 75, "Opacity", minimum=1, maximum=100, unit="%", group="Appearance"),
        Setting("stroke_color", Kind.COLOR, "#000000", "Outline colour", group="Appearance"),
        Setting("stroke_width", Kind.INT, 2, "Outline width", minimum=0, maximum=8, unit="px", group="Appearance"),
        Setting("margin", Kind.INT, 24, "Margin", minimum=0, maximum=500, unit="px", group="Appearance"),
        Setting("format", Kind.CHOICE, "same", "Output format", choices=("same", *_IMAGE_FORMATS), group="Output"),
        Setting("quality", Kind.INT, 90, "Quality", minimum=1, maximum=100, unit="%", group="Output", visible_if={"format": ("jpeg", "webp", "avif", "same")}),
        Setting("background", Kind.COLOR, "#ffffff", "JPEG background", group="Output", visible_if={"format": ("jpeg", "same")}),
        *output_settings(),
    )
    order = 130

    @classmethod
    def available_choices(cls, key: str) -> tuple[str, ...] | None:
        if key == "format":
            return ("same", *_available_image_formats())
        return None

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        text = str(options["text"]).strip()
        if not text:
            raise ToolError("Enter watermark text")
        if len(text) > 2000:
            raise ToolError("Watermark text is too long", hint="Use at most 2,000 characters.")
        info = image_engine.probe_image(source)
        if info is None:
            raise ToolError(f"{source.name} is not a supported image")
        requested = str(options["format"])
        fmt = image_engine.resolve_format_key("same", info.format) if requested == "same" else requested
        format_info = image_engine.OUTPUT_FORMATS.get(fmt)
        if format_info is None or not image_engine.format_available(fmt):
            raise ToolError(f"{fmt.upper()} output is not available", hint="Choose an available image format.")
        target = image_target(options, ctx.services, item, format_info.extension, name=f"{source.stem}_watermarked")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            image = load_image(source, ctx.services, ctx.control)
            try:
                rgba = image.convert("RGBA")
            finally:
                image.close()
            try:
                try:
                    text_rgb = ImageColor.getrgb(str(options["color"]))
                    stroke_rgb = ImageColor.getrgb(str(options["stroke_color"]))
                except ValueError as exc:
                    raise ToolError("Invalid watermark colour", hint="Use a HEX colour such as #ffffff.") from exc
                opacity = int(options["opacity"])
                fill = (*text_rgb[:3], (text_rgb[3] if len(text_rgb) == 4 else 255) * opacity // 100)
                stroke = (*stroke_rgb[:3], (stroke_rgb[3] if len(stroke_rgb) == 4 else 255) * opacity // 100)
                font_path = str(options["font_path"]).strip()
                try:
                    font = ImageFont.truetype(str(Path(font_path).expanduser()), int(options["font_size"])) if font_path else ImageFont.load_default(size=int(options["font_size"]))
                except OSError as exc:
                    raise ToolError(f"Cannot load watermark font: {exc}") from exc
                layer = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
                try:
                    draw = ImageDraw.Draw(layer)
                    stroke_width = int(options["stroke_width"])
                    left, top, right, bottom = draw.multiline_textbbox((0, 0), text, font=font, stroke_width=stroke_width)
                    text_width, text_height = right - left, bottom - top
                    margin = int(options["margin"])
                    position = str(options["position"])
                    x = margin if position.endswith("left") else rgba.width - text_width - margin
                    y = margin if position.startswith("top") else rgba.height - text_height - margin
                    if position == "center":
                        x = (rgba.width - text_width) // 2
                        y = (rgba.height - text_height) // 2
                    x = max(0, min(rgba.width - text_width, x))
                    y = max(0, min(rgba.height - text_height, y))
                    draw.multiline_text(
                        (x - left, y - top),
                        text,
                        font=font,
                        fill=fill,
                        stroke_width=stroke_width,
                        stroke_fill=stroke,
                    )
                    watermarked = Image.alpha_composite(rgba, layer)
                finally:
                    layer.close()
                try:
                    output = save_image(
                        watermarked,
                        target,
                        ctx,
                        format=format_info.pil,
                        quality=int(options["quality"]),
                        background=str(options["background"]),
                    )
                finally:
                    watermarked.close()
            finally:
                rgba.close()
        return ItemResult(outputs=[output], message=f"Watermark added · {format_info.label}")
