from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from app.core.errors import ToolError
from app.tools.base import RunContext, WorkItem
from app.tools.image import pdf_tools


def test_images_to_pdf_and_pdf_pages_to_images(services, tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (40, 30), (200, 20, 10)).save(first)
    Image.new("RGBA", (20, 10), (10, 40, 200, 128)).save(second)

    image_tool = services.plugins.get("image.to_pdf")
    render_tool = services.plugins.get("image.pdf_to_images")
    assert image_tool is not None and render_tool is not None
    pdf_options = image_tool.resolve_options(
        services,
        overrides={
            "dpi": 72,
            "output.location": "custom",
            "output.directory": str(tmp_path / "pdf"),
        },
    )
    pdf_result = image_tool.run_item(
        WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
        pdf_options,
        RunContext(services),
    )
    pdf = pdf_result.primary_output
    assert pdf is not None and pdf.read_bytes().startswith(b"%PDF-")

    image_options = render_tool.resolve_options(
        services,
        overrides={
            "format": "png",
            "dpi": 72,
            "page.start": 1,
            "page.end": 2,
            "output.location": "custom",
            "output.directory": str(tmp_path / "rendered"),
        },
    )
    image_result = render_tool.run_item(WorkItem(pdf), image_options, RunContext(services))
    assert len(image_result.outputs) == 2
    dimensions = []
    for output_path in image_result.outputs:
        with Image.open(output_path) as rendered:
            rendered.verify()
        with Image.open(output_path) as rendered:
            dimensions.append(rendered.size)
    assert dimensions == [(40, 30), (20, 10)]


def test_pdf_page_rendering_discards_staged_pages_after_failure(services, tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("pypdfium2")
    source = tmp_path / "sample.pdf"
    first = Image.new("RGB", (16, 12), (200, 30, 20))
    second = Image.new("RGB", (12, 16), (20, 30, 200))
    try:
        first.save(source, format="PDF", save_all=True, append_images=[second], resolution=72)
    finally:
        first.close()
        second.close()

    output_dir = tmp_path / "rendered"
    output_folder = output_dir / "sample_pages"
    output_folder.mkdir(parents=True)
    sentinel = output_folder / "keep.txt"
    sentinel.write_text("existing output must remain intact")

    calls = 0
    save_image = pdf_tools.save_image

    def fail_on_second_page(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ToolError("forced render failure")
        return save_image(*args, **kwargs)

    monkeypatch.setattr(pdf_tools, "save_image", fail_on_second_page)
    tool = services.plugins.get("image.pdf_to_images")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "format": "png",
            "dpi": 72,
            "output.location": "custom",
            "output.directory": str(output_dir),
            "output.overwrite": "overwrite",
        },
    )
    with pytest.raises(ToolError, match="forced render failure"):
        tool.run_item(WorkItem(source), options, RunContext(services))

    assert sentinel.read_text() == "existing output must remain intact"
    assert list(output_folder.iterdir()) == [sentinel]
    assert not list(output_dir.glob(".lmt-pdf-pages-*"))


def test_pdf_page_rendering_checks_pixel_budget_before_allocating_bitmaps(services, tmp_path: Path) -> None:
    pytest.importorskip("pypdfium2")
    source = tmp_path / "large-page.pdf"
    image = Image.new("RGB", (500, 500), (30, 60, 90))
    try:
        image.save(source, format="PDF", resolution=72)
    finally:
        image.close()

    tool = services.plugins.get("image.pdf_to_images")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "dpi": 600,
            "page.end": 1,
            "max_total_pixels": 1_000_000,
            "output.location": "custom",
            "output.directory": str(tmp_path / "rendered"),
        },
    )
    with pytest.raises(ToolError, match="pixel limit"):
        tool.run_item(WorkItem(source), options, RunContext(services))
    assert not (tmp_path / "rendered" / "large-page_pages").exists()
    assert not list((tmp_path / "rendered").glob(".lmt-pdf-pages-*"))
