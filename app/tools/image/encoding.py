"""Image Base64 conversion, SVG rasterisation and QR-code utilities."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.fsutil import part_file
from app.engines import image_engine
from app.engines.image_engine import (
    OUTPUT_FORMATS,
    ConvertSettings,
    convert_image,
    prepare,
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
from app.tools.image.common import (
    generated_image_target,
    image_target,
    load_image,
    save_image,
)

MAX_BASE64_CHARS = 64 * 1024 * 1024
_FORMATS = ("png", "jpeg", "webp", "avif")
_IMAGE_INPUTS = image_engine.input_extensions()


@register_tool
class Base64ToImage(BatchTool):
    """Decode Base64 image data and normalize it to a selected image format."""

    id = "image.from_base64"
    name = "Base64 to Image"
    description = "Decode Base64 image data or a Base64 data URI into an image file."
    category = Category.IMAGE
    icon = "image"
    keywords = ("image", "base64", "decode", "data uri")
    config_domain = "image"
    config_section = "from_base64"
    config_title = "Image tools"
    requires = ("pillow",)
    input_mode = InputMode.NONE
    options = (
        Setting("text", Kind.TEXT, "", "Base64 data", "Paste Base64 text or a data:image/...;base64 URI.", group="Input"),
        Setting("format", Kind.CHOICE, "png", "Output format", choices=_FORMATS, group="Output"),
        Setting("quality", Kind.INT, 90, "Quality", minimum=1, maximum=100, unit="%", group="Output", visible_if={"format": ("jpeg", "webp", "avif")}),
        Setting("background", Kind.COLOR, "#ffffff", "JPEG background", group="Output", visible_if={"format": ("jpeg",)}),
        *output_settings(),
    )
    order = 15

    @classmethod
    def available_choices(cls, key: str) -> tuple[str, ...] | None:
        if key == "format":
            return tuple(fmt for fmt in _FORMATS if fmt in image_engine.available_output_formats())
        return None

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        del item
        text = str(options["text"]).strip()
        if not text:
            raise ToolError("Paste Base64 image data first")
        if len(text) > MAX_BASE64_CHARS:
            raise ToolError("Base64 image data is too large", hint=f"Maximum encoded input size is {MAX_BASE64_CHARS:,} characters.")
        if text.startswith("data:"):
            header, separator, text = text.partition(",")
            if not separator or ";base64" not in header.lower():
                raise ToolError("Invalid image data URI", hint="Use data:image/<format>;base64,<data>.")
        compact = "".join(text.split())
        try:
            raw = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError("Invalid Base64 image data", hint="Check the alphabet and padding.") from exc
        if not raw or len(raw) > 48 * 1024 * 1024:
            raise ToolError("Decoded image is empty or exceeds the 48 MiB limit")
        source = ctx.temp_dir() / "decoded-image.bin"
        source.write_bytes(raw)
        output_format = str(options["format"])
        info = OUTPUT_FORMATS.get(output_format)
        if info is None or not image_engine.format_available(output_format):
            raise ToolError(f"{output_format.upper()} output is not available", hint="Install a Pillow build with that encoder.")
        target = generated_image_target(options, ctx.services, info.extension, name="base64_image")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            max_pixels = int(ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
            settings = ConvertSettings(
                format=output_format,
                quality=int(options["quality"]),
                background=options["background"],
                max_pixels=max_pixels,
            )
            result = convert_image(
                source,
                target.path,
                settings,
                control=ctx.control,
                progress=ctx.progress,
                locate=ctx.services.deps.path,
                env=ctx.services.deps.environment() or None,
            )
        return ItemResult(outputs=[result.output], message=f"{result.output_format} · {result.output_dimensions[0]}×{result.output_dimensions[1]}")


@register_tool
class SvgToPng(BatchTool):
    """Rasterize SVG files through the shared optional-backend renderer."""

    id = "image.svg_to_png"
    name = "SVG to PNG"
    description = "Rasterize SVG/SVGZ files at a chosen size using available SVG backends."
    category = Category.IMAGE
    icon = "image"
    keywords = ("svg", "png", "vector", "rasterize")
    config_domain = "image"
    config_section = "svg_to_png"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = frozenset({"svg", "svgz"})
    options = (
        Setting("width", Kind.INT, 0, "Width", "0 keeps the SVG's natural size or derives from height.", minimum=0, maximum=16384, unit="px", group="Output"),
        Setting("height", Kind.INT, 0, "Height", "0 keeps the SVG's natural size or derives from width.", minimum=0, maximum=16384, unit="px", group="Output"),
        *output_settings(),
    )
    order = 80

    def check_options(self, options: Mapping[str, Any]) -> None:
        if options["width"] == 0 and options["height"] == 0:
            return
        if max(options["width"], options["height"]) > 16384:
            raise ToolError("SVG output size must not exceed 16384 px per side")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No SVG file")
        max_pixels = int(ctx.services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
        width, height = int(options["width"]), int(options["height"])
        settings = ConvertSettings(
            format="png",
            resize_mode="fit" if width or height else "original",
            width=width,
            height=height,
            max_pixels=max_pixels,
        )
        prepared = prepare(
            source,
            settings,
            control=ctx.control,
            locate=ctx.services.deps.path,
            env=ctx.services.deps.environment() or None,
        )
        size = prepared.size
        try:
            target = image_target(options, ctx.services, item, "png", name=source.stem)
            with target:
                if target.skip:
                    return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
                output = save_image(prepared.image, target, ctx, format="PNG")
            return ItemResult(outputs=[output], message=f"PNG · {size[0]}×{size[1]}")
        finally:
            prepared.image.close()


@register_tool
class QrCodeGenerator(BatchTool):
    """Generate a QR code from text or a URL."""

    id = "image.qr_generator"
    name = "Text to QR Code"
    description = "Create a configurable PNG QR code from text or a URL."
    category = Category.IMAGE
    icon = "qr"
    keywords = ("qr", "qrcode", "text", "url", "generate")
    config_domain = "image"
    config_section = "qr_generator"
    config_title = "Image tools"
    requires = ("qrcode",)
    input_mode = InputMode.NONE
    options = (
        Setting("text", Kind.TEXT, "", "Text or URL", "Content encoded in the QR code.", group="Input"),
        Setting("error_correction", Kind.CHOICE, "M", "Error correction", "Higher correction tolerates more damage but makes the code denser.", choices=("L", "M", "Q", "H"), group="QR code"),
        Setting("box_size", Kind.INT, 10, "Pixels per module", minimum=2, maximum=32, unit="px", group="QR code"),
        Setting("foreground", Kind.COLOR, "#000000", "Foreground", group="Appearance"),
        Setting("background", Kind.COLOR, "#ffffff", "Background", group="Appearance"),
        *output_settings(),
    )
    order = 90

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        del item
        text = str(options["text"])
        if not text:
            raise ToolError("Enter text or a URL to encode")
        if len(text) > 4096:
            raise ToolError("QR content is too long", hint="Maximum content length is 4096 characters.")
        try:
            import qrcode
            from qrcode.constants import (
                ERROR_CORRECT_H,
                ERROR_CORRECT_L,
                ERROR_CORRECT_M,
                ERROR_CORRECT_Q,
            )
            from qrcode.exceptions import DataOverflowError
        except ImportError as exc:
            raise ToolError("QR generation requires the optional qrcode package", hint="Install the 'qr' extra with pip.") from exc
        correction = {"L": ERROR_CORRECT_L, "M": ERROR_CORRECT_M, "Q": ERROR_CORRECT_Q, "H": ERROR_CORRECT_H}[str(options["error_correction"])]
        code = qrcode.QRCode(version=None, error_correction=correction, box_size=int(options["box_size"]), border=4)
        code.add_data(text)
        try:
            code.make(fit=True)
            generated = code.make_image(fill_color=options["foreground"], back_color=options["background"])
            image = generated.get_image() if hasattr(generated, "get_image") else generated
        except (DataOverflowError, ValueError, OSError) as exc:
            raise ToolError(f"Could not generate QR code: {exc}") from exc
        size = image.size
        try:
            target = generated_image_target(options, ctx.services, "png", name="qr_code")
            with target:
                if target.skip:
                    return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
                output = save_image(image, target, ctx, format="PNG")
            return ItemResult(outputs=[output], message=f"QR code created · {size[0]}×{size[1]}")
        finally:
            image.close()


@register_tool
class QrCodeReader(BatchTool):
    """Read QR-code contents from images using the optional OpenCV backend."""

    id = "image.qr_reader"
    name = "QR Code Reader"
    description = "Detect and decode a QR code in each image using OpenCV."
    category = Category.IMAGE
    icon = "qr"
    keywords = ("qr", "qrcode", "reader", "scan", "decode")
    config_domain = "image"
    config_section = "qr_reader"
    config_title = "Image tools"
    requires = ("opencv",)
    input_extensions = _IMAGE_INPUTS
    options = output_settings()
    order = 100

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        try:
            import cv2
            import numpy as np
        except ImportError as exc:
            raise ToolError("QR reading requires the optional OpenCV package", hint="Install the 'opencv' extra with pip.") from exc
        image = load_image(source, ctx.services, ctx.control)
        try:
            rgb = image.convert("RGB")
            try:
                pixels = np.asarray(rgb)
                gray = cv2.cvtColor(pixels, cv2.COLOR_RGB2GRAY)
                decoded, _points, _straight = cv2.QRCodeDetector().detectAndDecode(gray)
            finally:
                rgb.close()
        except cv2.error as exc:
            raise ToolError(f"Could not decode QR code in {source.name}: {exc}") from exc
        finally:
            image.close()
        if not decoded:
            raise ToolError(f"No readable QR code found in {source.name}")
        target = image_target(options, ctx.services, item, "txt", name=f"{source.stem}_qr")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            with part_file(target.path) as temporary:
                temporary.write_text(decoded + "\n", encoding="utf-8")
                ctx.control.check()
        return ItemResult(outputs=[target.path], message="QR code decoded")
