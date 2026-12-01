"""Contact sheet layout and drawing (pure Pillow, no video needed)."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from PIL import Image, ImageChops, ImageFont

from app.core.errors import ProcessError, ToolError
from app.engines import contact_sheet as cs
from app.engines.contact_sheet import (
    SheetComposer,
    SheetHeader,
    SheetStyle,
    clock_decimals,
    format_clock,
    frame_label,
    grid_shape,
    load_font,
    thumb_geometry,
)

RED, GREEN, BLUE, YELLOW, WHITE, BLACK = (255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (255, 255, 255), (0, 0, 0)
BACKGROUND = (32, 33, 36)
DISPLAY = (160, 90)


@pytest.fixture(autouse=True)
def fresh_font_cache():
    cs._font_file.cache_clear()
    yield
    cs._font_file.cache_clear()


def plain(**extra) -> SheetStyle:
    """Only the grid: no labels, no header."""
    base = {"timestamp": False, "header": False, "spacing": 10, "padding": 20, "thumb_width": 160, "background": "#202124"}
    return SheetStyle(**(base | extra))


def solid(color, size=DISPLAY) -> Image.Image:
    return Image.new("RGB", size, color)


def build(style: SheetStyle, colors, *, display=DISPLAY, header=None, **kwargs) -> list[cs.SheetPage]:
    composer = SheetComposer(style, total=len(colors), display_size=display, header=header, **kwargs)
    return feed(composer, [(solid(color, composer.request_size), index * 10.0) for index, color in enumerate(colors)])


def feed(composer: SheetComposer, frames) -> list[cs.SheetPage]:
    """Add ``(image, time)`` pairs and collect every finished page, including the last one."""
    pages = [page for number, (image, time) in enumerate(frames) if (page := composer.add(image, time, number * 250))]
    last = composer.finish()
    return pages + ([last] if last else [])


# --------------------------------------------------------------------------- pure arithmetic
class TestThumbGeometry:
    @pytest.mark.parametrize(
        ("style", "display", "box", "image"),
        [
            (SheetStyle(thumb_width=0, thumb_height=0), (1920, 1080), (320, 180), (320, 180)),
            (SheetStyle(thumb_width=240, thumb_height=0), (1920, 1080), (240, 135), (240, 135)),
            (SheetStyle(thumb_width=0, thumb_height=90), (1920, 1080), (160, 90), (160, 90)),
            (SheetStyle(thumb_width=180, thumb_height=0), (1080, 1920), (180, 320), (180, 320)),
            (SheetStyle(thumb_width=100, thumb_height=100, fit="fit"), DISPLAY, (100, 100), (100, 56)),
            (SheetStyle(thumb_width=100, thumb_height=100, fit="fill"), DISPLAY, (100, 100), (178, 100)),
            (SheetStyle(thumb_width=100, thumb_height=100, fit="stretch"), DISPLAY, (100, 100), (100, 100)),
            (SheetStyle(thumb_width=160, thumb_height=90, fit="fit"), DISPLAY, (160, 90), (160, 90)),
        ],
    )
    def test_box_and_image(self, style, display, box, image) -> None:
        assert thumb_geometry(style, display) == (box, image)

    def test_extreme_aspect_ratios_stay_inside_the_limits(self) -> None:
        box, _image = thumb_geometry(SheetStyle(thumb_width=0, thumb_height=8192), (10, 8192))
        assert box == (10, 8192)
        box, _image = thumb_geometry(SheetStyle(thumb_width=4000), (4000, 1))
        assert box == (4000, 1)
        box, _image = thumb_geometry(SheetStyle(thumb_width=8000), (10, 8000))
        assert box[1] == cs.MAX_THUMB


class TestGridShape:
    @pytest.mark.parametrize(
        ("columns", "rows", "total", "expected"),
        [
            (5, 0, 25, (5, 5, 25, 1)),
            (5, 0, 7, (5, 2, 10, 1)),
            (0, 0, 25, (5, 5, 25, 1)),
            (0, 0, 20, (5, 4, 20, 1)),
            (0, 0, 1, (1, 1, 1, 1)),
            (5, 5, 60, (5, 5, 25, 3)),
            (3, 2, 7, (3, 2, 6, 2)),
            (5, 100, 10, (5, 2, 10, 1)),
            (0, 3, 7, (3, 3, 9, 1)),
            (0, 2, 100, (10, 2, 20, 5)),
            (10, 0, 4, (4, 1, 4, 1)),
        ],
    )
    def test_shapes(self, columns: int, rows: int, total: int, expected: tuple[int, int, int, int]) -> None:
        assert grid_shape(SheetStyle(columns=columns, rows=rows), total) == expected


class TestClock:
    @pytest.mark.parametrize(
        ("seconds", "decimals", "text"),
        [(83.5, 0, "00:01:23"), (83.5, 1, "00:01:23.5"), (83.567, 2, "00:01:23.56"), (83.567, 3, "00:01:23.567"), (3725, 0, "01:02:05"), (0, 0, "00:00:00")],
    )
    def test_format_clock(self, seconds: float, decimals: int, text: str) -> None:
        assert format_clock(seconds, decimals) == text

    @pytest.mark.parametrize(
        ("times", "decimals"),
        [([0, 2, 4], 0), ([3.08, 6.16, 9.25], 0), ([0, 0.5, 1.0], 1), ([0, 0.25], 3), ([5], 0), ([], 0), ([0.05, 0.1], 3)],
    )
    def test_decimals_follow_the_spacing(self, times: list[float], decimals: int) -> None:
        assert clock_decimals(times) == decimals

    def test_label_text(self) -> None:
        style = SheetStyle(timestamp=True, frame_number=True)
        assert frame_label(style, 83.5, 2087) == "00:01:23  #2087"
        assert frame_label(style, 83.5, -1) == "00:01:23"
        assert frame_label(SheetStyle(timestamp=False, frame_number=True), 5, 0) == "#0"
        assert frame_label(SheetStyle(timestamp=False, frame_number=False), 5, 3) == ""


class TestStyleValidation:
    def test_defaults_are_valid(self) -> None:
        SheetStyle().validate()

    @pytest.mark.parametrize(
        "extra",
        [
            {"fit": "zoom"},
            {"overlay_position": "middle"},
            {"columns": -1},
            {"columns": 201},
            {"rows": 201},
            {"thumb_width": 5},
            {"thumb_height": 9000},
            {"spacing": -1},
            {"padding": -1},
            {"border_width": -2},
            {"font_size": 2},
            {"font_size": 500},
            {"time_decimals": 4},
            {"background": "#12"},
            {"font_background": "not a colour"},
        ],
    )
    def test_invalid_values_are_rejected(self, extra: dict) -> None:
        with pytest.raises(ToolError):
            SheetComposer(SheetStyle(**extra), total=4, display_size=DISPLAY)

    def test_nothing_to_arrange(self) -> None:
        with pytest.raises(ToolError, match="no frames"):
            SheetComposer(SheetStyle(), total=0, display_size=DISPLAY)


# --------------------------------------------------------------------------- drawing
class TestGridPixels:
    def test_frames_sit_where_the_arithmetic_says(self) -> None:
        (page,) = build(plain(columns=2), [RED, GREEN, BLUE, YELLOW])
        image = page.image
        assert image.size == (2 * 20 + 2 * 160 + 10, 2 * 20 + 2 * 90 + 10)
        assert page.frames == 4 and page.number == 1
        assert image.getpixel((20 + 80, 20 + 45)) == RED
        assert image.getpixel((20 + 160 + 10 + 80, 20 + 45)) == GREEN
        assert image.getpixel((20 + 80, 20 + 90 + 10 + 45)) == BLUE
        assert image.getpixel((20 + 160 + 10 + 80, 20 + 90 + 10 + 45)) == YELLOW
        assert image.getpixel((20 + 160 + 5, 50)) == BACKGROUND, "spacing between the columns"
        assert image.getpixel((50, 20 + 90 + 5)) == BACKGROUND, "spacing between the rows"
        assert image.getpixel((5, 5)) == BACKGROUND and image.getpixel((image.width - 1, image.height - 1)) == BACKGROUND, "outer padding"

    def test_edges_of_a_thumbnail_are_exact(self) -> None:
        (page,) = build(plain(columns=2), [RED, GREEN])
        image = page.image
        assert image.getpixel((20, 20)) == RED and image.getpixel((20 + 159, 20 + 89)) == RED
        assert image.getpixel((19, 20)) == BACKGROUND and image.getpixel((20 + 160, 20)) == BACKGROUND
        assert image.getpixel((20, 19)) == BACKGROUND and image.getpixel((20, 20 + 90)) == BACKGROUND

    def test_border_is_drawn_around_the_thumbnail(self) -> None:
        (page,) = build(plain(columns=2, border_width=3, border_color="#ffffff"), [RED, GREEN])
        image = page.image
        assert image.size == (2 * 20 + 2 * 166 + 10, 2 * 20 + 96)
        assert image.getpixel((20, 20)) == WHITE and image.getpixel((20 + 165, 20 + 95)) == WHITE
        assert image.getpixel((20 + 3, 20 + 3)) == RED and image.getpixel((20 + 3 + 159, 20 + 3 + 89)) == RED
        assert image.getpixel((20 + 166 + 10 + 1, 20 + 1)) == WHITE and image.getpixel((20 + 166 + 10 + 4, 20 + 4)) == GREEN
        assert image.getpixel((20 + 166 + 4, 40)) == BACKGROUND

    def test_fit_letterboxes_with_the_cell_background(self) -> None:
        style = plain(columns=1, thumb_width=100, thumb_height=100, fit="fit", cell_background="#ff00ff")
        composer = SheetComposer(style, total=1, display_size=DISPLAY)
        assert composer.request_size == (100, 56)
        (page,) = feed(composer, [(solid(RED, (100, 56)), 0.0)])
        image = page.image
        assert image.size == (140, 140)
        assert image.getpixel((20 + 50, 20 + 2)) == (255, 0, 255), "bar above"
        assert image.getpixel((20 + 50, 20 + 50)) == RED
        assert image.getpixel((20 + 50, 20 + 100 - 3)) == (255, 0, 255), "bar below"

    def test_fill_crops_the_centre(self) -> None:
        style = plain(columns=1, thumb_width=90, thumb_height=90, fit="fill")
        composer = SheetComposer(style, total=1, display_size=DISPLAY)
        assert composer.request_size == (160, 90)
        frame = Image.new("RGB", (160, 90), RED)
        frame.paste(Image.new("RGB", (80, 90), BLUE), (80, 0))
        (page,) = feed(composer, [(frame, 0.0)])
        image = page.image
        assert image.size == (130, 130)
        assert image.getpixel((20 + 44, 50)) == RED
        assert image.getpixel((20 + 45, 50)) == BLUE, "the cut falls where the crop moved it: (160-90)/2 = 35 px in"

    def test_stretch_distorts_to_the_box(self) -> None:
        composer = SheetComposer(plain(columns=1, thumb_width=100, thumb_height=100, fit="stretch"), total=1, display_size=DISPLAY)
        assert composer.request_size == (100, 100)
        (page,) = feed(composer, [(solid(GREEN, (100, 100)), 0.0)])
        assert page.image.getpixel((70, 70)) == GREEN

    def test_frames_of_any_size_and_mode_are_accepted(self) -> None:
        composer = SheetComposer(plain(columns=2), total=3, display_size=DISPLAY)
        frames = [(solid(RED, (640, 360)), 0.0), (Image.new("RGBA", (50, 50), (0, 255, 0, 255)), 1.0), (Image.new("L", (160, 90), 128), 2.0)]
        (page,) = feed(composer, frames)
        image = page.image
        assert image.mode == "RGB" and image.size == (2 * 20 + 2 * 160 + 10, 2 * 20 + 2 * 90 + 10)
        assert image.getpixel((100, 65)) == RED
        assert image.getpixel((20 + 160 + 10 + 80, 65)) == GREEN
        assert image.getpixel((100, 20 + 90 + 10 + 45)) == (128, 128, 128)

    def test_fewer_columns_than_requested_when_there_are_few_frames(self) -> None:
        (page,) = build(plain(columns=10), [RED, GREEN, BLUE])
        assert page.image.width == 2 * 20 + 3 * 160 + 2 * 10


class TestPages:
    def test_a_full_page_is_returned_as_soon_as_it_is_complete(self) -> None:
        style = plain(columns=2, rows=2)
        composer = SheetComposer(style, total=5, display_size=DISPLAY)
        assert composer.layout.pages == 2
        assert [composer.add(solid(RED, composer.request_size), n) for n in range(3)] == [None, None, None]
        first = composer.add(solid(RED, composer.request_size), 3.0)
        assert first is not None and (first.number, first.frames) == (1, 4)
        assert first.image.size == composer.layout.page_size(2)
        assert composer.add(solid(BLUE, composer.request_size), 4.0) is None
        second = composer.finish()
        assert second is not None and (second.number, second.frames) == (2, 1)
        assert second.image.size == composer.layout.page_size(1), "the last page is only as tall as it needs to be"
        assert composer.finish() is None

    def test_no_empty_page_after_a_complete_one(self) -> None:
        composer = SheetComposer(plain(columns=2, rows=1), total=2, display_size=DISPLAY)
        composer.add(solid(RED, composer.request_size), 0.0)
        assert composer.add(solid(RED, composer.request_size), 1.0) is not None
        assert composer.finish() is None

    def test_missing_frames_trim_the_unused_rows(self) -> None:
        composer = SheetComposer(plain(columns=3), total=6, display_size=DISPLAY)
        assert composer.layout.rows == 2
        for n in range(3):
            composer.add(solid(RED, composer.request_size), n)
        page = composer.finish()
        assert page.image.size == composer.layout.page_size(1)
        assert page.image.height == 2 * 20 + 90

    def test_only_the_current_page_is_kept(self) -> None:
        composer = SheetComposer(plain(columns=1, rows=1), total=3, display_size=DISPLAY)
        page = composer.add(solid(RED, composer.request_size), 0.0)
        assert page is not None and composer._page is None

    def test_extra_frames_start_a_new_page_instead_of_failing(self) -> None:
        composer = SheetComposer(plain(columns=2, rows=1), total=2, display_size=DISPLAY)
        results = [composer.add(solid(RED, composer.request_size), n) for n in range(3)]
        assert results[1] is not None and results[2] is None
        assert composer.finish().frames == 1


def region_has(image: Image.Image, box: tuple[int, int, int, int], predicate) -> bool:
    """Whether any pixel inside ``box`` (left, top, right, bottom) satisfies ``predicate``."""
    region = image.crop(box)
    colors = region.getcolors(region.width * region.height) or []
    return any(predicate(color) for _count, color in colors)


class TestLabels:
    BOX = (20, 20, 160, 90)  # x, y, width, height of the first thumbnail (padding 20, no border)

    def corner(self, where: str) -> tuple[int, int]:
        x, y, w, h = self.BOX
        margin = 3  # max(2, 14 // 4)
        return (x + margin if "left" in where else x + w - margin - 1, y + margin if "top" in where else y + h - margin - 1)

    @pytest.mark.parametrize(
        ("position", "opposite"),
        [("bottom_right", "top_left"), ("top_left", "bottom_right"), ("top_right", "bottom_left"), ("bottom_left", "top_right")],
    )
    def test_label_sits_in_the_chosen_corner(self, position: str, opposite: str) -> None:
        style = plain(columns=1, timestamp=True, overlay_position=position, font_background="#000000ff", font_size=14)
        (page,) = build(style, [WHITE])
        assert page.image.getpixel(self.corner(position)) == BLACK
        assert page.image.getpixel(self.corner(opposite)) == WHITE

    def test_label_background_blends_with_the_picture(self) -> None:
        style = plain(columns=1, timestamp=True, font_background="#00000080")
        (page,) = build(style, [WHITE])
        value = page.image.getpixel(self.corner("bottom_right"))
        assert all(120 <= channel <= 135 for channel in value), value

    def test_label_text_is_drawn_in_the_font_colour(self) -> None:
        style = plain(columns=1, timestamp=True, font_background="#000000ff", font_color="#00ff00", font_size=20)
        (page,) = build(style, [RED])
        x, y, w, h = self.BOX
        assert region_has(page.image, (x + w - 120, y + h - 40, x + w, y + h), lambda px: px[1] > 200 and px[0] < 80)

    def test_frame_number_makes_the_label_wider(self) -> None:
        def label_width(**extra) -> int:
            style = plain(columns=1, font_background="#000000ff", **extra)
            (page,) = build(style, [RED])
            x, y, w, h = self.BOX
            row, column = y + h - 4, x + w - 4  # the last row of the label has no text in it
            width = 0
            while page.image.getpixel((column - width, row)) != RED:
                width += 1
            return width

        only_time = label_width(timestamp=True, frame_number=False)
        both = label_width(timestamp=True, frame_number=True)
        only_number = label_width(timestamp=False, frame_number=True)
        assert only_number < only_time < both

    def test_no_labels_no_pixels(self) -> None:
        with_labels = build(plain(columns=2, timestamp=False, frame_number=False), [RED, GREEN])[0].image
        reference = build(plain(columns=2), [RED, GREEN])[0].image
        assert ImageChops.difference(with_labels, reference).getbbox() is None

    def test_labels_that_do_not_fit_are_left_out_with_a_note(self) -> None:
        style = plain(columns=2, thumb_width=40, timestamp=True)
        composer = SheetComposer(style, total=2, display_size=DISPLAY)
        (page,) = feed(composer, [(solid(WHITE, composer.request_size), n) for n in range(2)])
        image = page.image
        assert not region_has(image, (0, 0, image.width, image.height), lambda px: px not in {WHITE, BACKGROUND})
        assert sum("left out" in note for note in composer.notes) == 1


class TestHeader:
    HEADER = SheetHeader("holiday.mp4", ("Size: 1.2 GB", "Duration: 00:42:10", "Resolution: 1920x1080", "Video: H.264", "25 fps", "Audio: AAC stereo"))

    def test_header_adds_height_but_not_width(self) -> None:
        without = SheetComposer(plain(columns=3), total=3, display_size=DISPLAY)
        with_header = SheetComposer(plain(columns=3, header=True), total=3, display_size=DISPLAY, header=self.HEADER)
        assert with_header.layout.grid_top > without.layout.grid_top
        assert with_header.layout.page_width == without.layout.page_width
        assert with_header.layout.page_size()[1] - without.layout.page_size()[1] == with_header.layout.grid_top - without.layout.grid_top

    def test_header_can_be_switched_off(self) -> None:
        composer = SheetComposer(plain(columns=3, header=False), total=3, display_size=DISPLAY, header=self.HEADER)
        assert composer.layout.grid_top == 20

    @pytest.mark.parametrize(("background", "light_text"), [("#202124", True), ("#ffffff", False)])
    def test_text_contrasts_with_the_background(self, background: str, light_text: bool) -> None:
        (page,) = build(plain(columns=3, header=True, background=background), [RED, GREEN, BLUE], header=self.HEADER)
        band = (0, 0, page.image.width, 40)
        if light_text:
            assert region_has(page.image, band, lambda px: min(px) > 200)
        else:
            assert region_has(page.image, band, lambda px: max(px) < 100)

    def test_thumbnails_start_below_the_header(self) -> None:
        composer = SheetComposer(plain(columns=3, header=True), total=3, display_size=DISPLAY, header=self.HEADER)
        (page,) = feed(composer, [(solid(color, composer.request_size), index) for index, color in enumerate((RED, GREEN, BLUE))])
        top = composer.layout.grid_top
        assert page.image.getpixel((20 + 80, top + 45)) == RED
        assert page.image.getpixel((20 + 80, top - 1)) == BACKGROUND

    def test_every_page_gets_the_header(self) -> None:
        pages = build(plain(columns=1, rows=1, header=True), [RED, GREEN], header=self.HEADER)
        assert len(pages) == 2
        for page in pages:
            assert region_has(page.image, (0, 0, page.image.width, 40), lambda px: min(px) > 200)

    def test_long_names_are_shortened_to_the_width(self) -> None:
        font = load_font("", 14)
        assert cs._fit_text("short.mp4", font, 400) == "short.mp4"
        shortened = cs._fit_text("x" * 500 + ".mp4", font, 200)
        assert shortened.endswith("...") and font.getlength(shortened) <= 200
        assert cs._fit_text("anything", font, 1) == ""

    def test_details_wrap_instead_of_overflowing(self) -> None:
        font = load_font("", 14)
        items = ("Size: 1.2 GB", "Duration: 00:42:10", "Resolution: 1920x1080", "Video: H.264")
        wide = cs._wrap_items(items, font, 2000)
        narrow = cs._wrap_items(items, font, 200)
        assert len(wide) == 1 and len(narrow) > 1
        assert all(font.getlength(line) <= 200 for line in narrow)
        assert [part.strip() for line in narrow for part in line.split("    ")] == list(items)
        assert cs._wrap_items((), font, 200) == []


class TestLimits:
    def test_format_side_limit_is_checked_before_anything_is_drawn(self) -> None:
        with pytest.raises(ToolError, match=r"WebP cannot store .*16,383") as caught:
            SheetComposer(plain(columns=50, thumb_width=320), total=100, display_size=DISPLAY, max_side=cs.FORMAT_MAX_SIDE["webp"], format_label="WebP")
        assert "Rows per sheet" in caught.value.hint

    def test_pixel_limit(self) -> None:
        style = plain(columns=10, thumb_width=1920)
        with pytest.raises(ToolError, match="megapixels") as caught:
            SheetComposer(style, total=100, display_size=(1920, 1080), max_pixels=50_000_000)
        assert "Settings" in caught.value.hint

    def test_rows_per_page_keeps_big_sheets_within_the_limit(self) -> None:
        style = plain(columns=10, rows=2, thumb_width=1920)
        composer = SheetComposer(style, total=100, display_size=(1920, 1080), max_pixels=100_000_000)
        assert composer.layout.pages == 5

    def test_no_limit_by_default_for_pixels(self) -> None:
        SheetComposer(plain(columns=10, thumb_width=1920), total=100, display_size=(1920, 1080))


class TestFonts:
    def test_default_font_always_works(self) -> None:
        font = load_font("", 14)
        assert font.getlength("00:01:23") > 20

    def test_unknown_family_falls_back_with_a_note(self) -> None:
        notes: list[str] = []
        font = load_font("Definitely Not An Installed Font 8841", 14, notes)
        assert font.getlength("abc") > 0
        assert len(notes) == 1 and "Definitely Not An Installed Font 8841" in notes[0]

    @pytest.mark.parametrize("family", ["/no/such/dir/font.ttf", "missing.otf"])
    def test_missing_font_file(self, family: str) -> None:
        notes: list[str] = []
        assert load_font(family, 14, notes).getlength("abc") > 0
        assert len(notes) == 1

    def test_file_that_is_not_a_font(self, tmp_path) -> None:
        bogus = tmp_path / "not-a-font.ttf"
        bogus.write_bytes(b"this is not a font")
        notes: list[str] = []
        assert load_font(str(bogus), 14, notes).getlength("abc") > 0
        assert len(notes) == 1

    def test_without_fontconfig_the_builtin_font_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def missing(*_args, **_kwargs):
            raise ProcessError("fc-match was not found")

        monkeypatch.setattr(cs, "run_process", missing)
        notes: list[str] = []
        assert load_font("", 14, notes).getlength("abc") > 0
        assert notes == [], "the default font needs no explanation"
        assert load_font("Some Family", 14, notes).getlength("abc") > 0
        assert len(notes) == 1

    @pytest.mark.skipif(shutil.which("fc-match") is None, reason="fontconfig is not installed")
    def test_fontconfig_names_and_files(self) -> None:
        out = subprocess.run(["fc-match", "-f", "%{family}\n%{file}", "sans-serif"], capture_output=True, text=True, check=False).stdout
        family, _, file = out.partition("\n")
        if not file or not family:
            pytest.skip("no default font")
        notes: list[str] = []
        by_file = load_font(file, 14, notes)
        by_name = load_font(family.split(",")[0].strip(), 14, notes)
        assert isinstance(by_file, ImageFont.FreeTypeFont) and by_file.path == file
        assert isinstance(by_name, ImageFont.FreeTypeFont)
        assert notes == []

    def test_a_missing_font_does_not_fail_a_sheet(self) -> None:
        style = plain(columns=2, timestamp=True, font_family="No Such Font 1234")
        composer = SheetComposer(style, total=2, display_size=DISPLAY)
        assert any("No Such Font 1234" in note for note in composer.notes)
        (page,) = feed(composer, [(solid(RED, composer.request_size), n) for n in range(2)])
        assert page.image.size[0] > 0
