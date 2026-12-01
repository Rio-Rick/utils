"""Shared image decoding and atomic output helpers for image utilities."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import Image, ImageColor

from app.core.control import JobControl
from app.core.errors import ToolError
from app.core.fsutil import part_file
from app.core.naming import OutputPlanner, OutputTarget, guard_output_sources
from app.core.services import Services
from app.engines.image_engine import ConvertSettings, prepare
from app.tools.base import RunContext, WorkItem, standalone_output_target


def load_image(path: Path, services: Services, control: JobControl | None = None) -> Image.Image:
    """Decode and orient one still frame using the same limits and optional backends as conversion."""
    max_pixels = int(services.config.get("advanced", "limits.max_image_pixels", 0) or 0)
    prepared = prepare(
        path,
        ConvertSettings(format="png", animated=False, max_pixels=max_pixels),
        control=control,
        locate=services.deps.path,
        env=services.deps.environment() or None,
    )
    return prepared.image


def image_target(
    options: Mapping[str, Any],
    services: Services,
    item: WorkItem,
    extension: str,
    *,
    name: str,
) -> OutputTarget:
    """Plan a sibling result while retaining batch folder structure and overwrite policy."""
    fallback = str(services.config.get("app", "directories.output", "") or "")
    planner = OutputPlanner.from_options(options, fallback_directory=fallback)
    target = planner.plan(
        item.source,
        extension,
        {"name": name},
        base_dir=item.base_dir,
        index=int(item.extra.get("index", 1)),
    )
    guard_output_sources(target, item.sources)
    return target


def generated_image_target(
    options: Mapping[str, Any],
    services: Services,
    extension: str,
    *,
    name: str,
) -> OutputTarget:
    """Reserve a result for a generator with no source image."""
    return standalone_output_target(options, services, extension, name=name)


def save_image(
    image: Image.Image,
    target: OutputTarget,
    ctx: RunContext,
    *,
    format: str,
    quality: int = 90,
    background: str = "#ffffff",
) -> Path:
    """Write a raster image atomically using safe format-specific defaults."""
    if target.skip:
        return target.path
    with part_file(target.path) as temporary:
        output = image
        if format.upper() in {"JPEG", "JPG"} and output.mode not in {"RGB", "L"}:
            try:
                color = ImageColor.getrgb(background)[:3]
            except ValueError as exc:
                raise ToolError("Invalid background colour", hint="Use a HEX colour such as #ffffff.") from exc
            canvas = Image.new("RGB", output.size, color)
            rgba = output.convert("RGBA")
            alpha = rgba.getchannel("A")
            try:
                canvas.paste(rgba, mask=alpha)
            finally:
                alpha.close()
                rgba.close()
            output = canvas
        save_options: dict[str, Any] = {}
        if format.upper() in {"JPEG", "JPG", "WEBP", "AVIF"}:
            save_options["quality"] = max(1, min(100, quality))
        if format.upper() == "PNG":
            save_options["compress_level"] = 6
        try:
            output.save(temporary, format=format.upper(), **save_options)
        except (OSError, ValueError) as exc:
            raise ToolError(f"Could not save {target.path.name}: {exc}") from exc
        finally:
            if output is not image:
                output.close()
        ctx.control.check()
    return target.path
