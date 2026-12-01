"""PDF/image conversion tools with optional, isolated PDF rendering."""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image, ImageColor

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.fsutil import part_file
from app.core.naming import OutputPlanner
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

_IMAGE_INPUTS = image_engine.input_extensions()
_IMAGE_FORMATS = ("png", "jpeg", "webp", "avif")


def _formats() -> tuple[str, ...]:
    return tuple(fmt for fmt in _IMAGE_FORMATS if image_engine.format_available(fmt))


def _background(value: Any) -> tuple[int, int, int]:
    try:
        return ImageColor.getrgb(str(value))[:3]
    except ValueError as exc:
        raise ToolError("Invalid background colour", hint="Use a HEX colour such as #ffffff.") from exc


def _commit_page_files(staged: list[Path], output_dir: Path, overwrite: str, ctx: RunContext) -> list[Path]:
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise ToolError(f"PDF output is not a safe folder: {output_dir}")
    destinations = [output_dir / path.name for path in staged]
    if len(set(destinations)) != len(destinations):
        raise ToolError("The page filename template produced duplicate output names")
    for destination in destinations:
        if destination.is_symlink():
            raise ToolError(f"Refusing to replace an existing symbolic link: {destination}")
        if destination.exists() and not destination.is_file():
            raise ToolError(f"PDF page output conflicts with a folder: {destination}")
        if destination.exists() and overwrite not in {"overwrite", "skip"}:
            raise ToolError(f"PDF page output already exists: {destination}")

    backup_dir = Path(tempfile.mkdtemp(prefix=".lmt-pdf-backup-", dir=output_dir.parent))
    backups: list[tuple[Path, Path]] = []
    committed: list[Path] = []
    rollback_failed = False
    try:
        for source, destination in zip(staged, destinations, strict=True):
            ctx.control.check()
            if destination.exists():
                if overwrite == "skip":
                    continue
                backup = backup_dir / destination.name
                os.replace(destination, backup)
                backups.append((backup, destination))
            os.replace(source, destination)
            committed.append(destination)
        return committed
    except BaseException as original:
        rollback_errors: list[str] = []
        backed_destinations = {destination for _backup, destination in backups}
        for destination in reversed(committed):
            if destination not in backed_destinations:
                try:
                    destination.unlink()
                except OSError as exc:
                    rollback_errors.append(f"Could not remove {destination}: {exc}")
        for backup, destination in reversed(backups):
            try:
                os.replace(backup, destination)
            except OSError as exc:
                rollback_errors.append(f"Could not restore {destination}: {exc}")
        if rollback_errors:
            rollback_failed = True
            raise ToolError(
                "PDF page output failed and some files could not be rolled back.",
                detail="\n".join([*rollback_errors, f"Backups were preserved at {backup_dir}"]),
                hint="Restore the listed files manually before removing the backup folder.",
            ) from original
        raise
    finally:
        if not rollback_failed:
            shutil.rmtree(backup_dir, ignore_errors=True)


@register_tool
class ImagesToPdf(BatchTool):
    """Combine a bounded set of images into one PDF document."""

    id = "image.to_pdf"
    name = "Images to PDF"
    description = "Combine selected images into a multi-page PDF without requiring an external converter."
    category = Category.IMAGE
    icon = "document"
    keywords = ("image", "pdf", "combine", "pages")
    config_domain = "image"
    config_section = "to_pdf"
    config_title = "Image tools"
    requires = ("pillow",)
    input_mode = InputMode.MERGE
    input_extensions = _IMAGE_INPUTS
    options = (
        Setting("dpi", Kind.INT, 150, "Page resolution", "Controls the physical page size in the PDF.", minimum=36, maximum=600, unit="dpi", group="PDF"),
        Setting("background", Kind.COLOR, "#ffffff", "Page background", "Transparent pixels are composited onto this colour.", group="PDF"),
        Setting("max_pages", Kind.INT, 50, "Maximum input images", minimum=1, maximum=500, advanced=True, group="Safety"),
        Setting("max_total_pixels", Kind.INT, 60_000_000, "Maximum total pixels", "Caps memory use while building a multi-page PDF.", minimum=1_000_000, maximum=200_000_000, advanced=True, group="Safety"),
        *output_settings(),
    )
    order = 140

    def check_options(self, options: Mapping[str, Any]) -> None:
        if int(options["max_total_pixels"]) < 1:
            raise ToolError("The total pixel limit must be greater than zero")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if not sources:
            raise ToolError("Add at least one image")
        if len(sources) > int(options["max_pages"]):
            raise ToolError(
                f"Too many images for one PDF ({len(sources):,})",
                hint=f"The current limit is {int(options['max_pages']):,} pages.",
            )
        background = _background(options["background"])
        max_pixels = int(options["max_total_pixels"])
        pages: list[Image.Image] = []
        total_pixels = 0
        try:
            for index, source in enumerate(sources, start=1):
                ctx.control.check()
                loaded = load_image(source, ctx.services, ctx.control)
                try:
                    total_pixels += loaded.width * loaded.height
                    if total_pixels > max_pixels:
                        raise ToolError(
                            f"These images contain more than {max_pixels:,} pixels in total",
                            hint="Reduce the number or resolution of the images, or raise the PDF pixel limit in advanced settings.",
                        )
                    rgba = loaded.convert("RGBA")
                finally:
                    loaded.close()
                page = Image.new("RGB", rgba.size, background)
                alpha = rgba.getchannel("A")
                try:
                    page.paste(rgba, mask=alpha)
                finally:
                    alpha.close()
                    rgba.close()
                pages.append(page)
                ctx.progress(index / len(sources), f"Preparing page {index} of {len(sources)}")

            first = sources[0]
            target = image_target(options, ctx.services, item, "pdf", name=f"{first.stem}_document")
            with target:
                if target.skip:
                    return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
                with part_file(target.path) as temporary:
                    try:
                        pages[0].save(
                            temporary,
                            format="PDF",
                            save_all=True,
                            append_images=pages[1:],
                            resolution=int(options["dpi"]),
                        )
                    except (OSError, ValueError) as exc:
                        raise ToolError(f"Could not create {target.path.name}: {exc}") from exc
                    ctx.control.check()
            return ItemResult(
                outputs=[target.path],
                message=f"PDF created · {len(pages)} page(s) · {target.path.stat().st_size:,} bytes",
                meta={"pages": len(pages), "pixels": total_pixels, "dpi": int(options["dpi"])},
            )
        finally:
            for page in pages:
                page.close()


@register_tool
class PdfPagesToImages(BatchTool):
    """Render a selected page range from a PDF into independent images."""

    id = "image.pdf_to_images"
    name = "PDF Pages to Images"
    description = "Render PDF pages as PNG, JPEG, WebP or AVIF using optional pypdfium2."
    category = Category.IMAGE
    icon = "document"
    keywords = ("pdf", "pages", "images", "render", "rasterize")
    config_domain = "image"
    config_section = "pdf_to_images"
    config_title = "Image tools"
    requires = ("pypdfium2",)
    input_extensions = frozenset({"pdf"})
    options = (
        Setting("format", Kind.CHOICE, "png", "Image format", choices=_IMAGE_FORMATS, group="Output"),
        Setting("dpi", Kind.INT, 150, "Resolution", minimum=36, maximum=600, unit="dpi", group="Output"),
        Setting("quality", Kind.INT, 90, "Quality", minimum=1, maximum=100, unit="%", group="Output", visible_if={"format": ("jpeg", "webp", "avif")}),
        Setting("page.start", Kind.INT, 1, "First page", minimum=1, maximum=100_000, group="Pages"),
        Setting("page.end", Kind.INT, 0, "Last page", "0 renders through the final page.", minimum=0, maximum=100_000, group="Pages"),
        Setting("max_pages", Kind.INT, 100, "Maximum pages per PDF", minimum=1, maximum=1000, advanced=True, group="Safety"),
        Setting("max_total_pixels", Kind.INT, 60_000_000, "Maximum rendered pixels", "Caps memory use across the selected pages.", minimum=1_000_000, maximum=200_000_000, advanced=True, group="Safety"),
        Setting("folder_template", Kind.STR, "{name}_pages", "Output folder name", "May use {name}, {index}, {pages} and {format}.", group="Output"),
        Setting("page_template", Kind.STR, "{name}_page_{page:03d}", "Page filename", "May use {name}, {page}, {pages}, {format} and {index}.", group="Output"),
        Setting("background", Kind.COLOR, "#ffffff", "JPEG background", group="Output", visible_if={"format": ("jpeg",)}),
        *output_settings(),
    )
    order = 150

    @classmethod
    def available_choices(cls, key: str) -> tuple[str, ...] | None:
        if key == "format":
            return _formats()
        return None

    def check_options(self, options: Mapping[str, Any]) -> None:
        if int(options["page.end"]) and int(options["page.end"]) < int(options["page.start"]):
            raise ToolError("The last page must be after the first page")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("No PDF file")
        try:
            import pypdfium2 as pdfium
        except ImportError as exc:
            raise ToolError("PDF rendering requires the optional pypdfium2 package", hint="Install the 'pdf' extra with pip.") from exc
        try:
            document = pdfium.PdfDocument(str(source))
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError(f"Cannot open {source.name}: {exc}", hint="Check that the file is a valid, readable PDF.") from exc
        outputs: list[Path] = []
        total_pixels = 0
        page = None
        bitmap = None
        folder_target = None
        try:
            total = len(document)
            if total < 1:
                raise ToolError(f"{source.name} contains no pages")
            start = int(options["page.start"])
            end = int(options["page.end"]) or total
            if start > total or end > total:
                raise ToolError(f"Page range {start}–{end} is outside this {total}-page document")
            selected = end - start + 1
            if selected > int(options["max_pages"]):
                raise ToolError(
                    f"The selected range has {selected:,} pages",
                    hint=f"Render no more than {int(options['max_pages']):,} pages per job or raise the advanced limit.",
                )
            scale = int(options["dpi"]) / 72.0
            max_total_pixels = int(options["max_total_pixels"])
            fmt = str(options["format"])
            format_info = image_engine.OUTPUT_FORMATS.get(fmt)
            if format_info is None or not image_engine.format_available(fmt):
                raise ToolError(f"{fmt.upper()} output is not available", hint="Choose an available image format.")
            planner = OutputPlanner.from_options(
                options,
                fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
            )
            folder_target = planner.plan_dir(
                source,
                str(options["folder_template"]),
                {"pages": selected, "format": format_info.extension},
                base_dir=item.base_dir,
                index=int(item.extra.get("index", 1)),
            )
            with folder_target:
                if folder_target.skip:
                    return ItemResult(outputs=[folder_target.path], skipped=True, message="Skipped: output folder already exists")
                staging = Path(tempfile.mkdtemp(prefix=".lmt-pdf-pages-", dir=folder_target.path.parent))
                page_planner = replace(
                    planner,
                    location="custom",
                    directory=str(staging),
                    preserve_structure=False,
                    template=str(options["page_template"]),
                )
                try:
                    for position, page_number in enumerate(range(start, end + 1), start=1):
                        ctx.control.check()
                        page = document[page_number - 1]
                        try:
                            points_width, points_height = page.get_size()
                            pixel_width = math.ceil(float(points_width) * scale)
                            pixel_height = math.ceil(float(points_height) * scale)
                        except (TypeError, ValueError, OverflowError) as exc:
                            raise ToolError(f"Cannot determine the size of PDF page {page_number}: {exc}") from exc
                        if pixel_width < 1 or pixel_height < 1:
                            raise ToolError(f"PDF page {page_number} has invalid dimensions")
                        page_pixels = pixel_width * pixel_height
                        if total_pixels + page_pixels > max_total_pixels:
                            raise ToolError(
                                f"Rendering these pages would exceed the {max_total_pixels:,}-pixel limit",
                                hint="Lower the resolution, select fewer pages or raise the advanced pixel limit.",
                            )
                        total_pixels += page_pixels
                        bitmap = page.render(scale=scale)
                        image = bitmap.to_pil()
                        try:
                            page_target = page_planner.plan(
                                source,
                                format_info.extension,
                                {"page": page_number, "pages": total, "format": format_info.extension},
                                index=int(item.extra.get("index", 1)),
                            )
                            if page_target.path in outputs:
                                raise ToolError("The page filename template produced duplicate output names")
                            with page_target:
                                if page_target.skip:
                                    raise ToolError("The page filename template produced duplicate output names")
                                outputs.append(
                                    save_image(
                                        image,
                                        page_target,
                                        ctx,
                                        format=format_info.pil,
                                        quality=int(options["quality"]),
                                        background=str(options["background"]),
                                    )
                                )
                        finally:
                            image.close()
                            bitmap.close()
                            bitmap = None
                            page.close()
                            page = None
                        ctx.progress(position / selected, f"Rendered page {page_number} of {end}")
                    ctx.control.check()
                    outputs = _commit_page_files(outputs, folder_target.path, planner.overwrite, ctx)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
        except ToolError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError(f"Could not render {source.name}: {exc}") from exc
        finally:
            if bitmap is not None:
                bitmap.close()
            if page is not None:
                page.close()
            document.close()
        return ItemResult(
            outputs=outputs,
            message=f"{len(outputs)} page image(s) created in {folder_target.path.name}",
            meta={"pages": len(outputs), "format": str(options["format"]), "dpi": int(options["dpi"]), "pixels": total_pixels},
        )
