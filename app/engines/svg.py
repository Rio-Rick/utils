"""Rasterising SVG files.

Pillow cannot read SVG, so the first available backend is used:

1. ``cairosvg`` (pip, optional)
2. ``rsvg-convert`` (librsvg)
3. ImageMagick
4. QtSvg (always installed with the application; fonts need a running Qt application)

All backends run with argument lists (no shell) and honour the cancel control.
"""

from __future__ import annotations

import io
import logging
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageColor

from app.core.control import JobControl
from app.core.errors import Cancelled, DependencyMissing, ToolError
from app.engines.process import path_arg, run_process

log = logging.getLogger(__name__)

SVG_EXTENSIONS = frozenset({"svg", "svgz"})
MAX_SIDE = 16384
MAX_SOURCE_BYTES = 32 * 1024 * 1024
Locator = Callable[[str], "str | None"]
_LENGTH_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Z%]*)\s*$")
_UNIT_SCALE = {"": 1.0, "px": 1.0, "in": 96.0, "cm": 96 / 2.54, "mm": 96 / 25.4, "pt": 96 / 72, "pc": 16.0}


def _clamp_size(width: int | None, height: int | None) -> tuple[int | None, int | None]:
    return (
        min(int(width), MAX_SIDE) if width else None,
        min(int(height), MAX_SIDE) if height else None,
    )


def _read_source(path: Path) -> bytes:
    """Read a bounded SVG document, including a bounded decompression of SVGZ."""
    try:
        with path.open("rb") as source:
            data = source.read(MAX_SOURCE_BYTES + 1)
    except OSError as exc:
        raise ToolError(f"Cannot read {path.name}: {exc.strerror or exc}") from exc
    if len(data) > MAX_SOURCE_BYTES:
        raise ToolError(f"{path.name} is too large to render safely", hint=f"SVG source files are limited to {MAX_SOURCE_BYTES // (1024 * 1024)} MB.")
    if path.suffix.lower() != ".svgz" and data[:2] != b"\x1f\x8b":
        return data
    import gzip

    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
            expanded = compressed.read(MAX_SOURCE_BYTES + 1)
    except (OSError, EOFError) as exc:
        raise ToolError(f"{path.name} is not a valid compressed SVG: {exc}") from exc
    if len(expanded) > MAX_SOURCE_BYTES:
        raise ToolError(f"{path.name} expands beyond the safe SVG size limit", hint=f"SVG source files are limited to {MAX_SOURCE_BYTES // (1024 * 1024)} MB.")
    return expanded


def _length_px(value: str | None, relative: float) -> float | None:
    if not value:
        return None
    match = _LENGTH_RE.fullmatch(value)
    if not match:
        return None
    number = float(match[1])
    unit = match[2].lower()
    if unit == "%":
        number *= relative / 100
    elif unit in _UNIT_SCALE:
        number *= _UNIT_SCALE[unit]
    else:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _intrinsic_size(path: Path) -> tuple[float, float]:
    """Estimate the root SVG viewport before a raster backend allocates its output."""
    data = _read_source(path)
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return 300.0, 150.0
    view_box: tuple[float, float] | None = None
    raw_view_box = root.attrib.get("viewBox", "")
    try:
        values = [float(part) for part in re.split(r"[\s,]+", raw_view_box.strip()) if part]
        if len(values) == 4 and all(math.isfinite(value) for value in values) and values[2] > 0 and values[3] > 0:
            view_box = values[2], values[3]
    except ValueError:
        pass
    default_width, default_height = view_box or (300.0, 150.0)
    width = _length_px(root.attrib.get("width"), default_width) or default_width
    height = _length_px(root.attrib.get("height"), default_height) or default_height
    if view_box:
        ratio = view_box[0] / view_box[1]
    else:
        ratio = 2.0
    if not root.attrib.get("width"):
        width = height * ratio
    if not root.attrib.get("height"):
        height = width / ratio
    return width, height


def _render_size(path: Path, width: int | None, height: int | None, max_pixels: int) -> tuple[int, int]:
    natural_width, natural_height = _intrinsic_size(path)
    if width and height:
        scale = min(width / natural_width, height / natural_height)
    elif width:
        scale = width / natural_width
    elif height:
        scale = height / natural_height
    else:
        scale = 1.0
    scale = min(scale, MAX_SIDE / max(natural_width, natural_height))
    out_width, out_height = max(1, round(natural_width * scale)), max(1, round(natural_height * scale))
    if max_pixels and out_width * out_height > max_pixels:
        raise ToolError(
            f"{path.name} would render to {out_width:,} x {out_height:,} px, more than the configured image limit",
            hint="Choose a smaller output size or raise 'advanced.limits.max_image_pixels' in Settings.",
        )
    return out_width, out_height


def render_svg(
    path: Path,
    *,
    width: int | None = None,
    height: int | None = None,
    background: str | None = None,
    locate: Locator | None = None,
    control: JobControl | None = None,
    env: dict[str, str] | None = None,
    max_pixels: int = 0,
) -> Image.Image:
    """Rasterise ``path``. ``width``/``height`` request a size (the aspect ratio is kept; one may be ``None``).

    ``locate("rsvg_convert" | "imagemagick")`` returns an executable path or ``None``.
    ``background`` (``#rrggbb``) fills transparent areas; ``None`` keeps transparency.
    """
    width, height = _clamp_size(width, height)
    width, height = _render_size(path, width, height, max_pixels)
    errors: list[str] = []
    backends: list[tuple[str, Callable[[], Image.Image]]] = [
        ("cairosvg", lambda: _cairosvg(path, width, height)),
        ("rsvg-convert", lambda: _rsvg(path, width, height, locate, control, env)),
        ("ImageMagick", lambda: _magick(path, width, height, locate, control, env)),
        ("QtSvg", lambda: _qt(path, width, height)),
    ]
    for name, backend in backends:
        try:
            image = backend()
        except Cancelled:
            raise
        except DependencyMissing:
            continue
        except Exception as exc:  # a backend failing must not hide the next one
            log.debug("SVG backend %s failed for %s: %s", name, path, exc)
            errors.append(f"{name}: {exc}")
            continue
        if max(image.size) > MAX_SIDE or (max_pixels and image.width * image.height > max_pixels):
            image.close()
            raise ToolError(
                f"The SVG renderer returned an image larger than the configured limit for {path.name}",
                hint="Choose a smaller output size or raise 'advanced.limits.max_image_pixels' in Settings.",
            )
        image = image.convert("RGBA")
        if background:
            canvas = Image.new("RGBA", image.size, ImageColor.getrgb(background)[:3] + (255,))
            canvas.alpha_composite(image)
            return canvas.convert("RGB")
        return image
    detail = "; ".join(errors)
    raise ToolError(
        f"Cannot render {path.name}: no working SVG renderer",
        hint="Install cairosvg (pip install cairosvg) or librsvg (rsvg-convert).",
        detail=detail,
    )


def _cairosvg(path: Path, width: int | None, height: int | None) -> Image.Image:
    try:
        import cairosvg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise DependencyMissing("cairosvg") from exc
    data = cairosvg.svg2png(url=str(path), output_width=width, output_height=height)
    return Image.open(io.BytesIO(data)).copy()


def _rsvg(path: Path, width: int | None, height: int | None, locate: Locator | None, control: JobControl | None, env: dict[str, str] | None) -> Image.Image:
    exe = locate("rsvg_convert") if locate else None
    if not exe:
        raise DependencyMissing("rsvg_convert")
    argv = [exe, "--format=png", "--keep-aspect-ratio"]
    if width:
        argv.append(f"--width={width}")
    if height:
        argv.append(f"--height={height}")
    argv.append(path_arg(path))
    result = run_process(argv, control=control, env=env, capture_stdout=True, stdout_limit=512 * 1024 * 1024)
    return Image.open(io.BytesIO(result.stdout)).copy()


def _magick(path: Path, width: int | None, height: int | None, locate: Locator | None, control: JobControl | None, env: dict[str, str] | None) -> Image.Image:
    exe = locate("imagemagick") if locate else None
    if not exe:
        raise DependencyMissing("imagemagick")
    argv = [exe, "-background", "none", "-density", "192", f"svg:{path_arg(path)}"]
    if width or height:
        argv += ["-resize", f"{width or ''}x{height or ''}"]
    argv.append("png:-")
    result = run_process(argv, control=control, env=env, capture_stdout=True, stdout_limit=512 * 1024 * 1024)
    return Image.open(io.BytesIO(result.stdout)).copy()


def _qt(path: Path, width: int | None, height: int | None) -> Image.Image:
    try:
        from PySide6.QtCore import QByteArray, Qt
        from PySide6.QtGui import QGuiApplication, QImage, QPainter
        from PySide6.QtSvg import QSvgRenderer
    except ImportError as exc:
        raise DependencyMissing("PySide6 QtSvg") from exc
    if QGuiApplication.instance() is None:
        raise DependencyMissing("Qt application (needed for SVG text rendering)")
    data = _read_source(path)
    renderer = QSvgRenderer(QByteArray(data))
    if not renderer.isValid():
        raise ToolError(f"{path.name} is not a valid SVG file")
    natural = renderer.defaultSize()
    nw, nh = max(natural.width(), 1), max(natural.height(), 1)
    if width and height:
        scale = min(width / nw, height / nh)
    elif width:
        scale = width / nw
    elif height:
        scale = height / nh
    else:
        scale = 1.0
    out_w, out_h = max(1, round(nw * scale)), max(1, round(nh * scale))
    if out_w > MAX_SIDE or out_h > MAX_SIDE:
        raise ToolError("SVG render size is too large")
    image = QImage(out_w, out_h, QImage.Format.Format_RGBA8888_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        renderer.render(painter)
    finally:
        painter.end()
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    raw = bytes(image.constBits())
    return Image.frombuffer("RGBA", (out_w, out_h), raw, "raw", "RGBA", image.bytesPerLine(), 1).copy()


__all__ = ["SVG_EXTENSIONS", "render_svg"]
