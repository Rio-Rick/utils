"""Arranging video frames into a contact sheet (pure Pillow: no FFmpeg, no Qt).

:class:`SheetComposer` is fed one frame at a time and hands back every finished page, so only
the page being built is held in memory, however long the video is. :func:`thumb_geometry` and
:func:`grid_shape` are the pure layout arithmetic behind it.

Frame numbers start at 0, like FFmpeg's ``select=eq(n,...)``.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont

from app.core.errors import ProcessError, ToolError
from app.core.formatting import timecode
from app.engines.process import run_process

log = logging.getLogger(__name__)

FIT_MODES = ("fit", "fill", "stretch")
POSITIONS = ("top_left", "top_right", "bottom_left", "bottom_right")
DEFAULT_THUMB_WIDTH = 320
MIN_THUMB = 16
MAX_THUMB = 8192
MAX_GRID = 200
MIN_FONT_SIZE = 6
MAX_FONT_SIZE = 200
DEFAULT_MAX_SIDE = 100_000
FORMAT_MAX_SIDE = {"jpeg": 65_500, "webp": 16_383}  # what the encoders can store per side
_MIN_MARGIN = 6


# --------------------------------------------------------------------------- style and results
@dataclass(frozen=True, slots=True)
class SheetStyle:
    """Everything that decides how a sheet looks.

    ``columns`` 0 = automatic (about square). ``rows`` 0 = as many as needed on one page; a
    positive value is the number of rows per page and more pages are made when the frames do not
    fit. ``thumb_width``/``thumb_height`` 0 = follow the video's aspect ratio (both 0 = 320 px
    wide). ``fit`` decides what happens when the box and the video disagree on the aspect ratio:
    ``fit`` letterboxes, ``fill`` crops, ``stretch`` distorts. The border is drawn *around* each
    thumbnail. Colours are ``#rrggbb`` (``#rrggbbaa`` for ``font_background``/``font_color``).
    """

    columns: int = 5
    rows: int = 0
    thumb_width: int = DEFAULT_THUMB_WIDTH
    thumb_height: int = 0
    fit: str = "fit"
    cell_background: str = "#000000"
    spacing: int = 8
    padding: int = 16
    background: str = "#202124"
    border_width: int = 0
    border_color: str = "#ffffff"
    timestamp: bool = True
    frame_number: bool = False
    time_decimals: int = 0
    overlay_position: str = "bottom_right"
    font_family: str = ""
    font_size: int = 14
    font_color: str = "#ffffff"
    font_background: str = "#000000b3"
    header: bool = True

    def validate(self) -> None:
        """Raise :class:`ToolError` for values the layout cannot honour."""
        if self.fit not in FIT_MODES:
            raise ToolError(f"Unknown thumbnail fit mode: {self.fit}", hint=f"Choose one of: {', '.join(FIT_MODES)}.")
        if self.overlay_position not in POSITIONS:
            raise ToolError(f"Unknown label position: {self.overlay_position}", hint=f"Choose one of: {', '.join(POSITIONS)}.")
        for name, value in (("columns", self.columns), ("rows", self.rows)):
            if not 0 <= value <= MAX_GRID:
                raise ToolError(f"The number of {name} must be between 0 and {MAX_GRID}", hint="0 means automatic.")
        for name, value in (("width", self.thumb_width), ("height", self.thumb_height)):
            if value and not MIN_THUMB <= value <= MAX_THUMB:
                raise ToolError(f"The thumbnail {name} must be 0 (automatic) or between {MIN_THUMB} and {MAX_THUMB} px")
        if min(self.spacing, self.padding, self.border_width) < 0:
            raise ToolError("Spacing, padding and border width cannot be negative")
        if not MIN_FONT_SIZE <= self.font_size <= MAX_FONT_SIZE:
            raise ToolError(f"The font size must be between {MIN_FONT_SIZE} and {MAX_FONT_SIZE}")
        if not 0 <= self.time_decimals <= 3:
            raise ToolError("Time labels can show 0 to 3 decimals")
        for colour in (self.cell_background, self.background, self.border_color, self.font_color, self.font_background):
            _rgba(colour)


@dataclass(frozen=True, slots=True)
class SheetHeader:
    """Text above the grid: a title line (the file name) and short facts about the video."""

    title: str
    details: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SheetLayout:
    """The computed geometry of a sheet (all sizes in pixels)."""

    columns: int
    rows: int  # rows of a full page
    per_page: int
    pages: int
    thumb: tuple[int, int]  # the visible thumbnail box
    image: tuple[int, int]  # the scaled frame: inside the box (fit), over it (fill) or equal (stretch)
    border: int
    spacing: int
    padding: int
    grid_top: int  # y of the first row (below the header)

    @property
    def cell(self) -> tuple[int, int]:
        """Thumbnail box plus its border."""
        return self.thumb[0] + 2 * self.border, self.thumb[1] + 2 * self.border

    @property
    def page_width(self) -> int:
        return 2 * self.padding + self.columns * self.cell[0] + (self.columns - 1) * self.spacing

    def rows_for(self, frames: int) -> int:
        """Rows needed for ``frames`` frames on one page."""
        return max(1, math.ceil(frames / self.columns))

    def page_size(self, rows: int | None = None) -> tuple[int, int]:
        """Size of a page with ``rows`` rows (a full page by default)."""
        rows = self.rows if rows is None else rows
        height = self.grid_top + rows * self.cell[1] + (rows - 1) * self.spacing + self.padding
        return self.page_width, height


@dataclass(slots=True)
class SheetPage:
    """A finished page: its image, its 1-based number and how many frames it holds."""

    image: Image.Image
    number: int
    frames: int


# --------------------------------------------------------------------------- pure helpers
def _rgba(text: str) -> tuple[int, int, int, int]:
    try:
        r, g, b, a = ImageColor.getcolor(text, "RGBA")
    except ValueError:
        raise ToolError(f"Invalid colour '{text}'", hint="Use #rrggbb (or #rrggbbaa).") from None
    return r, g, b, a


def thumb_geometry(style: SheetStyle, display_size: tuple[int, int]) -> tuple[tuple[int, int], tuple[int, int]]:
    """``(box, image)``: the visible thumbnail box and the size the scaled frame has in it.

    ``image`` is also the size to ask a frame source for. With an automatic width or height the
    box simply follows the video, so the two are equal.
    """
    dw, dh = max(1, display_size[0]), max(1, display_size[1])
    width, height = style.thumb_width, style.thumb_height
    if not width and not height:
        width = DEFAULT_THUMB_WIDTH
    if not width or not height:
        if height:
            width = round(height * dw / dh)
        else:
            height = round(width * dh / dw)
        box = (min(MAX_THUMB, max(1, width)), min(MAX_THUMB, max(1, height)))
        return box, box
    box = (width, height)
    if style.fit == "stretch":
        return box, box
    scale = min(width / dw, height / dh) if style.fit == "fit" else max(width / dw, height / dh)
    scaled = (max(1, round(dw * scale)), max(1, round(dh * scale)))
    if style.fit == "fit":
        return box, (min(width, scaled[0]), min(height, scaled[1]))
    return box, (max(width, scaled[0]), max(height, scaled[1]))


def grid_shape(style: SheetStyle, total: int) -> tuple[int, int, int, int]:
    """``(columns, rows per page, frames per page, pages)`` for ``total`` frames."""
    columns, rows = style.columns, style.rows
    if columns <= 0:
        columns = math.ceil(total / rows) if rows > 0 else math.ceil(math.sqrt(total))
    columns = max(1, min(columns, total))  # more columns than frames would only add empty space
    needed = math.ceil(total / columns)
    rows = needed if rows <= 0 else min(rows, needed)
    per_page = columns * rows
    return columns, rows, per_page, math.ceil(total / per_page)


def format_clock(seconds: float, decimals: int = 0) -> str:
    """``83.5`` -> ``"00:01:23"`` (``"00:01:23.5"`` with one decimal)."""
    if decimals <= 0:
        return timecode(seconds)
    text = timecode(seconds, fraction=True)
    return text[: len(text) - (3 - min(3, decimals))]


def clock_decimals(times: Sequence[float]) -> int:
    """Decimals the labels need so that neighbouring frames never show the same time."""
    ordered = sorted(times)
    gaps = [b - a for a, b in zip(ordered, ordered[1:], strict=False) if b - a > 1e-9]
    smallest = min(gaps, default=math.inf)
    if smallest >= 1 - 1e-9:
        return 0
    if smallest >= 0.1 - 1e-9 and all(abs(t * 10 - round(t * 10)) < 0.01 for t in ordered):
        return 1
    return 3


def frame_label(style: SheetStyle, time: float, number: int) -> str:
    """The text on a thumbnail (empty when both overlays are off)."""
    parts: list[str] = []
    if style.timestamp:
        parts.append(format_clock(time, style.time_decimals))
    if style.frame_number and number >= 0:
        parts.append(f"#{number}")
    return "  ".join(parts)


# --------------------------------------------------------------------------- fonts
@lru_cache(maxsize=32)
def _font_file(family: str) -> str | None:
    """A font file for ``family`` (a file path or a fontconfig name), or ``None``."""
    if family:
        candidate = Path(family).expanduser()
        if candidate.is_file():
            return str(candidate)
        if os.sep in family or family.lower().endswith((".ttf", ".otf", ".ttc")):
            return None  # it was meant as a file, and there is none
    try:
        result = run_process(
            ["fc-match", "-f", "%{family}\n%{file}", family or "sans-serif"],
            timeout=5,
            capture_stdout=True,
            stdout_limit=64 * 1024,
            check=False,
        )
    except ProcessError:
        return None  # no fontconfig on this machine
    if result.returncode != 0:
        return None
    families, _, file = result.stdout.decode("utf-8", "replace").partition("\n")
    # fc-match always answers; for a named font make sure it is that font and not the substitute
    if family and family.lower() not in {name.strip().lower() for name in families.split(",")}:
        return None
    return file.strip() or None


def load_font(family: str, size: int, notes: list[str] | None = None) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """The font for labels: the given family or file, else the system sans-serif, else Pillow's own.

    A named font that cannot be used appends an explanation to ``notes``; the default is used
    instead (a missing font never fails a job). Fonts are not shared between callers, so jobs
    running in parallel never draw with the same font object.
    """
    family = family.strip()
    path = _font_file(family)
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None
    if path:
        try:
            font = ImageFont.truetype(path, size)
        except OSError:
            log.debug("font %s cannot be opened", path)
    if font is None and family and notes is not None:
        notes.append(f"The font '{family}' was not found or cannot be used; the default font is used instead.")
    return font if font is not None else ImageFont.load_default(size)


def _line_height(font: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> int:
    try:
        ascent, descent = font.getmetrics()  # type: ignore[union-attr]
    except AttributeError:  # Pillow's bitmap font
        _left, top, _right, bottom = font.getbbox("Ag")
        return int(bottom - top)
    return int(ascent + descent)


def _fit_text(text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, width: int) -> str:
    """``text`` shortened with ``...`` until it is at most ``width`` px wide."""
    if font.getlength(text) <= width:
        return text
    while text and font.getlength(text + "...") > width:
        text = text[:-1]
    return text + "..." if text else ""


def _wrap_items(items: Sequence[str], font: ImageFont.FreeTypeFont | ImageFont.ImageFont, width: int) -> list[str]:
    """Place the items side by side, starting a new line when the next one does not fit."""
    separator = "    "
    lines: list[str] = []
    current = ""
    for item in items:
        item = _fit_text(item, font, width)
        if not item:
            continue
        candidate = f"{current}{separator}{item}" if current else item
        if current and font.getlength(candidate) > width:
            lines.append(current)
            current = item
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], weight: float) -> tuple[int, int, int]:
    return tuple(round(x * (1 - weight) + y * weight) for x, y in zip(a, b, strict=True))  # type: ignore[return-value]


def _contrast_text(background: tuple[int, int, int]) -> tuple[int, int, int]:
    """Near-black on light backgrounds, near-white on dark ones."""
    r, g, b = background
    return (24, 24, 24) if 0.299 * r + 0.587 * g + 0.114 * b > 150 else (238, 238, 238)


# --------------------------------------------------------------------------- composer
class SheetComposer:
    """Builds the pages of a contact sheet, one frame at a time.

    ``total`` is the number of frames that are planned (it sizes the grid); fewer may arrive when
    some cannot be extracted, in which case unused rows of the last page are trimmed. Ask for
    frames of :attr:`request_size` - others are scaled here, and an oversized frame is fine.
    ``max_pixels`` (0 = no limit) and ``max_side`` protect against absurd canvases and are
    checked before anything is allocated.
    """

    def __init__(
        self,
        style: SheetStyle,
        *,
        total: int,
        display_size: tuple[int, int],
        header: SheetHeader | None = None,
        max_pixels: int = 0,
        max_side: int = DEFAULT_MAX_SIDE,
        format_label: str = "this format",
    ) -> None:
        style.validate()
        if total < 1:
            raise ToolError("There are no frames to arrange")
        self.style = style
        self.total = total
        self.notes: list[str] = []
        self._background = _rgba(style.background)[:3]
        self._border_color = _rgba(style.border_color)[:3]
        self._cell_background = _rgba(style.cell_background)[:3]
        self._label_color = _rgba(style.font_color)
        self._label_background = _rgba(style.font_background)
        self._font = load_font(style.font_family, style.font_size, self.notes)
        self._header_lines: list[tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont, tuple[int, int, int]]] = []
        self._header_margin = 0

        columns, rows, per_page, pages = grid_shape(style, total)
        box, image = thumb_geometry(style, display_size)
        provisional = SheetLayout(columns, rows, per_page, pages, box, image, style.border_width, style.spacing, style.padding, style.padding)
        grid_top = style.padding
        if style.header and header is not None and (header.title or header.details):
            grid_top = self._layout_header(header, provisional.page_width)
        self.layout = SheetLayout(columns, rows, per_page, pages, box, image, style.border_width, style.spacing, style.padding, grid_top)
        self._check_canvas(max_pixels, max_side, format_label)
        self._page: Image.Image | None = None
        self._draw: ImageDraw.ImageDraw | None = None
        self._rows_allocated = 0
        self._count = 0
        self._pages_done = 0
        self._label_skipped = False

    @property
    def request_size(self) -> tuple[int, int]:
        """The frame size that needs no further scaling here."""
        return self.layout.image

    # ----- setup
    def _layout_header(self, header: SheetHeader, page_width: int) -> int:
        """Lay out the header text and return the y at which the grid starts."""
        style = self.style
        margin = max(style.padding, _MIN_MARGIN)
        available = max(1, page_width - 2 * margin)
        text_color = _contrast_text(self._background)
        muted = _mix(text_color, self._background, 0.3)
        title_font = load_font(style.font_family, round(style.font_size * 1.25))
        y = margin
        if header.title:
            self._header_lines.append((_fit_text(header.title, title_font, available), title_font, text_color))
            y += _line_height(title_font)
        for line in _wrap_items(header.details, self._font, available):
            self._header_lines.append((line, self._font, muted))
            y += _line_height(self._font)
        self._header_margin = margin
        return y + max(style.spacing, style.font_size // 2)

    def _check_canvas(self, max_pixels: int, max_side: int, format_label: str) -> None:
        width, height = self.layout.page_size()
        if max(width, height) > max_side:
            raise ToolError(
                f"The contact sheet would be {width:,} x {height:,} px, which {format_label} cannot store (at most {max_side:,} px per side)",
                hint="Use smaller thumbnails, fewer columns, or set 'Rows per sheet' to split the result into several sheets.",
            )
        if max_pixels and width * height > max_pixels:
            raise ToolError(
                f"The contact sheet would be {width:,} x {height:,} px ({width * height / 1e6:,.0f} megapixels), "
                f"more than the limit of {max_pixels / 1e6:,.0f} MP",
                hint="Use smaller thumbnails or fewer columns, set 'Rows per sheet' to split the result, or raise the limit in Settings → Advanced.",
            )

    # ----- feeding
    def add(self, image: Image.Image, time: float, number: int = -1) -> SheetPage | None:
        """Place one frame. Returns the finished page when this frame filled it, else ``None``."""
        if self._page is None:
            self._begin_page()
        self._place(self._normalised(image), time, number)
        self._count += 1
        return self._end_page() if self._count >= self.layout.per_page else None

    def finish(self) -> SheetPage | None:
        """The page that is still being built (``None`` when the last frame completed a page)."""
        return self._end_page() if self._page is not None and self._count else None

    def _normalised(self, image: Image.Image) -> Image.Image:
        if image.mode != "RGB":
            image = image.convert("RGB")
        if image.size != self.layout.image:
            image = image.resize(self.layout.image, Image.Resampling.LANCZOS)
        return image

    def _begin_page(self) -> None:
        layout = self.layout
        remaining = self.total - self._pages_done * layout.per_page
        planned = layout.per_page if remaining <= 0 else min(layout.per_page, remaining)
        self._rows_allocated = layout.rows_for(planned)
        self._page = Image.new("RGB", layout.page_size(self._rows_allocated), self._background)
        self._draw = ImageDraw.Draw(self._page, "RGBA")
        self._count = 0
        y = self._header_margin
        for text, font, color in self._header_lines:
            self._draw.text((self._header_margin, y), text, font=font, fill=color)
            y += _line_height(font)

    def _end_page(self) -> SheetPage:
        assert self._page is not None  # noqa: S101 - internal invariant
        image = self._page
        used = self.layout.rows_for(self._count)
        if used < self._rows_allocated:
            width, height = self.layout.page_size(used)
            image = image.crop((0, 0, width, height))
            self._page.close()
        self._pages_done += 1
        page = SheetPage(image, self._pages_done, self._count)
        self._page = None
        self._draw = None
        self._count = 0
        return page

    # ----- drawing
    def _place(self, image: Image.Image, time: float, number: int) -> None:
        assert self._page is not None and self._draw is not None  # noqa: S101
        layout, draw = self.layout, self._draw
        cell_w, cell_h = layout.cell
        column, row = self._count % layout.columns, self._count // layout.columns
        x0 = layout.padding + column * (cell_w + layout.spacing)
        y0 = layout.grid_top + row * (cell_h + layout.spacing)
        box_w, box_h = layout.thumb
        x, y = x0 + layout.border, y0 + layout.border
        if layout.border:
            draw.rectangle((x0, y0, x0 + cell_w - 1, y0 + cell_h - 1), fill=self._border_color)
        width, height = image.size
        if self.style.fit == "fill":
            left, top = (width - box_w) // 2, (height - box_h) // 2
            self._page.paste(image.crop((left, top, left + box_w, top + box_h)), (x, y))
        else:
            if (width, height) != (box_w, box_h):
                draw.rectangle((x, y, x + box_w - 1, y + box_h - 1), fill=self._cell_background)
            self._page.paste(image, (x + (box_w - width) // 2, y + (box_h - height) // 2))
        label = frame_label(self.style, time, number)
        if label:
            self._draw_label(label, x, y)

    def _draw_label(self, label: str, x: int, y: int) -> None:
        assert self._draw is not None  # noqa: S101
        style = self.style
        box_w, box_h = self.layout.thumb
        pad_x, pad_y = max(2, style.font_size // 4), max(1, style.font_size // 8)
        margin = max(2, style.font_size // 4)
        width = math.ceil(self._draw.textlength(label, font=self._font)) + 2 * pad_x
        height = _line_height(self._font) + 2 * pad_y
        if width + 2 * margin > box_w or height + 2 * margin > box_h:
            if not self._label_skipped:
                self._label_skipped = True
                self.notes.append("Some labels were left out: the thumbnails are too small for the font size.")
            return
        vertical, horizontal = style.overlay_position.split("_")
        left = x + margin if horizontal == "left" else x + box_w - margin - width
        top = y + margin if vertical == "top" else y + box_h - margin - height
        self._draw.rectangle((left, top, left + width - 1, top + height - 1), fill=self._label_background)
        self._draw.text((left + pad_x, top + pad_y), label, font=self._font, fill=self._label_color)
