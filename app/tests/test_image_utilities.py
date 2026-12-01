from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from app.core.errors import ToolError
from app.core.naming import OutputTarget
from app.tools.base import InputMode, RunContext, WorkItem
from app.tools.image.common import save_image


def _run(services, tool_id: str, source: Path, tmp_path: Path, overrides: dict | None = None):
    tool = services.plugins.get(tool_id)
    assert tool is not None
    directory = tmp_path / tool_id.replace(".", "-")
    options = tool.resolve_options(
        services,
        overrides={
            **(overrides or {}),
            "output.location": "custom",
            "output.directory": str(directory),
        },
    )
    result = tool.run_item(WorkItem(source, extra={"index": 1}), options, RunContext(services))
    return result, result.primary_output


def test_base64_metadata_format_hash_and_color_tools(services, tmp_path: Path) -> None:
    source = tmp_path / "sample.png"
    Image.new("RGBA", (4, 3), (10, 20, 30, 200)).save(source)

    _, base64_file = _run(services, "image.to_base64", source, tmp_path, {"data_uri": True})
    assert base64_file is not None
    encoded = base64_file.read_text().strip()
    assert encoded.startswith("data:image/png;base64,")
    assert base64.b64decode(encoded.partition(",")[2]) == source.read_bytes()

    _, metadata_file = _run(services, "image.metadata", source, tmp_path)
    assert metadata_file is not None
    metadata = json.loads(metadata_file.read_text())
    assert metadata["dimensions"] == [4, 3]
    assert metadata["format"] == "PNG"
    assert metadata["has_alpha"] is True
    assert "GPSInfo" not in metadata["exif"]

    _, format_file = _run(services, "image.format_inspector", source, tmp_path)
    assert format_file is not None
    assert json.loads(format_file.read_text())["extension_matches"] is True

    _, hash_file = _run(services, "image.hash", source, tmp_path)
    assert hash_file is not None
    hashes = json.loads(hash_file.read_text())
    assert len(hashes["sha256"]) == 64
    assert len(hashes["dhash"]) == 16

    _, color_file = _run(services, "image.color_picker", source, tmp_path, {"x": 1, "y": 2})
    assert color_file is not None
    color = json.loads(color_file.read_text())
    assert color["coordinate"] == [1, 2]
    assert color["hex"] == "#0a141e"
    assert color["alpha"] == 200


def test_duplicate_image_finder_groups_exact_pixel_matches(services, tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    other = tmp_path / "other.png"
    Image.new("RGB", (3, 2), (80, 40, 10)).save(first)
    shutil.copyfile(first, second)
    Image.new("RGB", (3, 2), (0, 0, 0)).save(other)

    tool = services.plugins.get("image.duplicates")
    assert tool is not None and tool.input_mode is InputMode.MERGE
    directory = tmp_path / "duplicates"
    options = tool.resolve_options(
        services,
        overrides={"match": "pixels", "output.location": "custom", "output.directory": str(directory)},
    )
    work = WorkItem(first, label="3 images", extra={"index": 1, "sources": [str(first), str(second), str(other)]})
    result = tool.run_item(work, options, RunContext(services))
    report = json.loads(result.primary_output.read_text())
    assert report["files_scanned"] == 3
    assert len(report["duplicates"]) == 1
    assert set(report["duplicates"][0]["files"]) == {str(first), str(second)}


def test_metadata_viewer_refuses_corrupt_images(services, tmp_path: Path) -> None:
    source = tmp_path / "broken.png"
    source.write_bytes(b"not an image")
    tool = services.plugins.get("image.metadata")
    assert tool is not None
    options = tool.resolve_options(services)
    with pytest.raises(ToolError, match="supported image"):
        tool.run_item(WorkItem(source), options, RunContext(services))


def test_image_comparison_refuses_to_replace_a_secondary_input(services, tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (4, 3), "black").save(first)
    Image.new("RGB", (4, 3), "white").save(second)
    original = second.read_bytes()
    tool = services.plugins.get("image.comparison")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "output.location": "same",
            "output.naming_template": "second",
            "output.overwrite": "overwrite",
        },
    )
    with pytest.raises(ToolError, match="overwrite an input file"):
        tool.run_item(
            WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
            options,
            RunContext(services),
        )
    assert second.read_bytes() == original


def test_image_comparison_palette_and_watermark_outputs_are_valid(services, tmp_path: Path) -> None:
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (4, 3), "black").save(first)
    Image.new("RGB", (4, 3), "white").save(second)

    comparison = services.plugins.get("image.comparison")
    assert comparison is not None
    comparison_options = comparison.resolve_options(
        services,
        overrides={
            "mode": "difference",
            "output.location": "custom",
            "output.directory": str(tmp_path / "comparison"),
        },
    )
    comparison_result = comparison.run_item(
        WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
        comparison_options,
        RunContext(services),
    )
    image_output, report_output = comparison_result.outputs
    with Image.open(image_output) as output:
        output.verify()
    report = json.loads(report_output.read_text())
    assert report["different_pixels"] == 12
    assert report["mean_absolute_difference"] == 255.0

    _, palette_output = _run(services, "image.palette", first, tmp_path)
    palette = json.loads(palette_output.read_text())
    assert palette["sample_size"] == [4, 3]
    assert palette["colors"][0]["hex"] == "#000000"

    watermark_source = tmp_path / "watermark-source.png"
    Image.new("RGB", (100, 80), "black").save(watermark_source)
    _, watermark_output = _run(
        services,
        "image.watermark",
        watermark_source,
        tmp_path,
        {"text": "MARK", "position": "center", "font_size": 24, "format": "png"},
    )
    with Image.open(watermark_source) as original, Image.open(watermark_output) as watermarked:
        original_rgba = original.convert("RGBA")
        try:
            difference = ImageChops.difference(original_rgba, watermarked)
            try:
                visible_difference = difference.convert("RGB")
                try:
                    assert visible_difference.getbbox() is not None
                finally:
                    visible_difference.close()
            finally:
                difference.close()
        finally:
            original_rgba.close()


def test_shared_image_writer_applies_quality_to_avif(services, tmp_path: Path, monkeypatch) -> None:
    image = Image.new("RGB", (4, 4), "blue")
    target = OutputTarget(tmp_path / "quality.avif")
    captured = {}

    def fake_save(_image, path, *, format, **options):
        captured.update(format=format, **options)
        Path(path).write_bytes(b"encoded")

    monkeypatch.setattr(Image.Image, "save", fake_save)
    try:
        with target:
            save_image(image, target, RunContext(services), format="AVIF", quality=23)
    finally:
        image.close()
    assert captured == {"format": "AVIF", "quality": 23}
