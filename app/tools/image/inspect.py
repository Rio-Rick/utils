"""Image metadata, format, hashing, colour sampling and Base64 tools."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.fsutil import part_file
from app.engines import image_engine
from app.engines.image_engine import probe_image
from app.tools.base import (
    BatchTool,
    Category,
    InputMode,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
    standalone_output_target,
)
from app.tools.image.common import image_target, load_image
from app.tools.output import write_json_target

_IMAGE_INPUTS = image_engine.input_extensions()
_LIMIT = 1 << 30
_PIXEL_HASH_TILE = (1024, 256)


def _pixel_digest(image: Image.Image, ctx: RunContext) -> str:
    """Hash decoded pixels in bounded tiles instead of allocating a second full-size byte buffer."""
    digest = hashlib.sha256()
    digest.update(f"{image.width}x{image.height}:".encode())
    tile_width, tile_height = _PIXEL_HASH_TILE
    for top in range(0, image.height, tile_height):
        for left in range(0, image.width, tile_width):
            ctx.control.check()
            tile = image.crop((left, top, min(left + tile_width, image.width), min(top + tile_height, image.height)))
            try:
                digest.update(tile.tobytes())
            finally:
                tile.close()
    return digest.hexdigest()


def _digest_file(path: Path, ctx: RunContext) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                ctx.control.check()
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise ToolError(f"Cannot read {path.name}: {exc.strerror or exc}") from exc
    return digest.hexdigest()


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return str(value)


def _exif_data(path: Path, include_gps: bool, services, ctx: RunContext) -> dict[str, Any]:
    if path.suffix.lower() in {".svg", ".svgz"}:
        return {}
    image = load_image(path, services, ctx.control)
    image.close()
    try:
        with Image.open(path) as original:
            exif = original.getexif()
            result: dict[str, Any] = {}
            for tag, value in exif.items():
                name = ExifTags.TAGS.get(tag, str(tag))
                if name == "GPSInfo" and not include_gps:
                    continue
                if name == "GPSInfo" and include_gps:
                    try:
                        gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
                        result[name] = {
                            ExifTags.GPSTAGS.get(key, str(key)): _json_value(item)
                            for key, item in gps.items()
                        }
                    except (AttributeError, KeyError, TypeError):
                        result[name] = _json_value(value)
                else:
                    result[name] = _json_value(value)
            return result
    except (OSError, ValueError) as exc:
        raise ToolError(f"Cannot read metadata from {path.name}: {exc}") from exc


def _image_report_target(options: Mapping[str, Any], services, item: WorkItem, suffix: str):
    source = item.source
    if source is None:
        return standalone_output_target(options, services, "json", name=suffix)
    return image_target(options, services, item, "json", name=f"{source.stem}_{suffix}")


@register_tool
class ImageToBase64(BatchTool):
    """Encode an image file into a streaming Base64 text file."""

    id = "image.to_base64"
    name = "Image to Base64"
    description = "Encode image files as Base64 text, optionally with a data-URI header."
    category = Category.IMAGE
    icon = "code"
    keywords = ("image", "base64", "data uri", "encode")
    config_domain = "image"
    config_section = "to_base64"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("data_uri", Kind.BOOL, False, "Include data-URI header", group="Encoding"),
        *output_settings(),
    )
    order = 20

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise ToolError(f"Cannot read {source.name}: {exc.strerror or exc}") from exc
        if size > _LIMIT:
            raise ToolError("Image is too large to encode", hint="Base64 output is limited to 1 GiB per file.")
        info = probe_image(source)
        if info is None:
            raise ToolError(f"{source.name} is not a supported image")
        mime = "image/svg+xml" if info.format == "SVG" else mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        target = image_target(options, ctx.services, item, "txt", name=f"{source.stem}_base64")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            with (
                source.open("rb") as input_stream,
                part_file(target.path) as temporary,
                temporary.open("wb") as output_stream,
            ):
                if options["data_uri"]:
                    output_stream.write(f"data:{mime};base64,".encode("ascii"))
                processed = 0
                while True:
                    ctx.control.check()
                    chunk = input_stream.read(57 * 1024)
                    if not chunk:
                        break
                    output_stream.write(base64.b64encode(chunk))
                    processed += len(chunk)
                    if size:
                        ctx.progress(processed / size, "Encoding")
                output_stream.write(b"\n")
                ctx.control.check()
        return ItemResult(outputs=[target.path], message=f"Base64 saved ({size:,} bytes)")


@register_tool
class ImageMetadataViewer(BatchTool):
    """Export image headers and EXIF tags as a privacy-aware JSON report."""

    id = "image.metadata"
    name = "Image Metadata Viewer"
    description = "Inspect image dimensions, format, frame count and EXIF metadata."
    category = Category.IMAGE
    icon = "info"
    keywords = ("image", "metadata", "exif", "camera", "gps", "inspect")
    config_domain = "image"
    config_section = "metadata"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("include_gps", Kind.BOOL, False, "Include GPS coordinates", "Location data can be sensitive.", group="Metadata"),
        *output_settings(),
    )
    order = 30

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        info = probe_image(source)
        if info is None:
            raise ToolError(f"{source.name} is not a supported image")
        exif = _exif_data(source, bool(options["include_gps"]), ctx.services, ctx)
        record = {
            "file": source.name,
            "format": info.format,
            "extension": source.suffix.lower().lstrip("."),
            "dimensions": [info.width, info.height],
            "mode": info.mode,
            "frames": info.frames,
            "size_bytes": info.size_bytes,
            "has_alpha": info.has_alpha,
            "has_icc_profile": info.icc_profile,
            "exif": exif,
        }
        target = _image_report_target(options, ctx.services, item, "metadata")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=f"{info.format} · {info.width}×{info.height} · {len(exif)} EXIF tags")


@register_tool
class ImageFormatInspector(BatchTool):
    """Report the detected image format and extension/MIME mismatch."""

    id = "image.format_inspector"
    name = "Image Format Inspector"
    description = "Inspect a file's actual image format, dimensions, MIME type and extension match."
    category = Category.IMAGE
    icon = "search"
    keywords = ("image", "format", "mime", "inspect", "extension")
    config_domain = "image"
    config_section = "format_inspector"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = output_settings()
    order = 40

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        info = probe_image(source)
        if info is None:
            raise ToolError(f"{source.name} is not a supported image")
        actual_extension = image_engine.format_for_extension(source.suffix)
        record = {
            "file": source.name,
            "detected_format": info.format,
            "declared_extension": source.suffix.lower().lstrip("."),
            "mime_type": mimetypes.guess_type(source.name)[0] or "application/octet-stream",
            "dimensions": [info.width, info.height],
            "mode": info.mode,
            "frames": info.frames,
            "size_bytes": info.size_bytes,
            "extension_matches": actual_extension is None or actual_extension.upper() == info.format.upper(),
        }
        target = _image_report_target(options, ctx.services, item, "format")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=f"{info.format} · {mimetypes.guess_type(source.name)[0] or 'unknown MIME'}")


@register_tool
class ImageHash(BatchTool):
    """Compute file SHA-256 and a difference hash of the first image frame."""

    id = "image.hash"
    name = "Image Hash"
    description = "Generate SHA-256 and a perceptual difference hash for each image."
    category = Category.IMAGE
    icon = "hash"
    keywords = ("image", "hash", "sha256", "perceptual", "dhash")
    config_domain = "image"
    config_section = "hash"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = output_settings()
    order = 50

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        image = load_image(source, ctx.services, ctx.control)
        try:
            gray = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            try:
                pixels = [gray.getpixel((x, y)) for y in range(8) for x in range(9)]
            finally:
                gray.close()
        finally:
            image.close()
        bits = [pixels[row * 9 + column] > pixels[row * 9 + column + 1] for row in range(8) for column in range(8)]
        dhash = f"{sum(int(bit) << index for index, bit in enumerate(bits)):016x}"
        record = {"file": source.name, "sha256": _digest_file(source, ctx), "dhash": dhash}
        target = _image_report_target(options, ctx.services, item, "hash")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=f"SHA-256 {record['sha256'][:16]}… · dHash {dhash}")


@register_tool
class DuplicateImageFinder(BatchTool):
    """Find byte-identical or pixel-identical images in one batch."""

    id = "image.duplicates"
    name = "Duplicate Image Finder"
    description = "Group exact duplicate image files by bytes or decoded pixel data."
    category = Category.IMAGE
    icon = "copy"
    keywords = ("image", "duplicate", "deduplicate", "same")
    config_domain = "image"
    config_section = "duplicates"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    input_mode = InputMode.MERGE
    options = (
        Setting("match", Kind.CHOICE, "pixels", "Compare", choices=("pixels", "file bytes"), choice_labels={"pixels": "Decoded pixels", "file bytes": "Exact file bytes"}, group="Matching"),
        *output_settings(),
    )
    order = 60

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) < 2:
            raise ToolError("Add at least two images to search for duplicates")
        groups: dict[str, list[str]] = defaultdict(list)
        for index, path in enumerate(sources):
            ctx.control.check()
            if options["match"] == "file bytes":
                key = _digest_file(path, ctx)
            else:
                image = load_image(path, ctx.services, ctx.control)
                try:
                    rgba = image.convert("RGBA")
                    try:
                        key = _pixel_digest(rgba, ctx)
                    finally:
                        rgba.close()
                finally:
                    image.close()
            groups[key].append(str(path))
            ctx.progress((index + 1) / len(sources), "Comparing")
        duplicates = [{"hash": key, "files": paths} for key, paths in groups.items() if len(paths) > 1]
        target = _image_report_target(options, ctx.services, item, "duplicates")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, {"match": options["match"], "files_scanned": len(sources), "duplicates": duplicates}, ctx)
        return ItemResult(outputs=[target.path], message=f"{len(duplicates)} duplicate group(s) in {len(sources)} images")


@register_tool
class ImageColorPicker(BatchTool):
    """Sample a pixel at a given coordinate from each image."""

    id = "image.color_picker"
    name = "Image Color Picker"
    description = "Sample a pixel by x/y coordinates and report its HEX, RGB and alpha values."
    category = Category.IMAGE
    icon = "palette"
    keywords = ("image", "color", "colour", "picker", "pixel", "hex", "rgb")
    config_domain = "image"
    config_section = "color_picker"
    config_title = "Image tools"
    requires = ("pillow",)
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("x", Kind.INT, 0, "X coordinate", minimum=0, maximum=1_000_000, unit="px", group="Pixel"),
        Setting("y", Kind.INT, 0, "Y coordinate", minimum=0, maximum=1_000_000, unit="px", group="Pixel"),
        *output_settings(),
    )
    order = 70

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No input image")
        image = load_image(source, ctx.services, ctx.control)
        try:
            x, y = int(options["x"]), int(options["y"])
            if x >= image.width or y >= image.height:
                raise ToolError(f"Pixel ({x}, {y}) is outside the {image.width}×{image.height} image")
            rgba = image.convert("RGBA")
            try:
                red, green, blue, alpha = rgba.getpixel((x, y))
            finally:
                rgba.close()
        finally:
            image.close()
        result = {
            "file": source.name,
            "coordinate": [x, y],
            "hex": f"#{red:02x}{green:02x}{blue:02x}",
            "rgb": [red, green, blue],
            "alpha": alpha,
        }
        target = _image_report_target(options, ctx.services, item, "color")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, result, ctx)
        return ItemResult(outputs=[target.path], message=f"{result['hex']} · RGB {red}, {green}, {blue} · alpha {alpha}")
