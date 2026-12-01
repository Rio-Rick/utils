from __future__ import annotations

from pathlib import Path

from PIL import Image

from app.tools.base import RunContext, WorkItem


def test_image_metadata_remover_strips_all_metadata_or_only_gps(services, tmp_path: Path) -> None:
    source = tmp_path / "with-exif.jpg"
    exif = Image.Exif()
    exif[0x010F] = "Toolkit test camera"
    exif[0x8825] = {1: "N"}
    Image.new("RGB", (16, 12), (80, 120, 160)).save(source, exif=exif)

    tool = services.plugins.get("image.remove_metadata")
    assert tool is not None
    gps_options = tool.resolve_options(
        services,
        overrides={
            "mode": "gps",
            "output.location": "custom",
            "output.directory": str(tmp_path / "gps-clean"),
        },
    )
    gps_output = tool.run_item(WorkItem(source), gps_options, RunContext(services)).primary_output
    assert gps_output is not None
    with Image.open(gps_output) as cleaned:
        cleaned_exif = cleaned.getexif()
        assert cleaned_exif.get(0x010F) == "Toolkit test camera"
        assert 0x8825 not in cleaned_exif

    all_options = tool.resolve_options(
        services,
        overrides={
            "mode": "all",
            "output.location": "custom",
            "output.directory": str(tmp_path / "all-clean"),
        },
    )
    all_output = tool.run_item(WorkItem(source), all_options, RunContext(services)).primary_output
    assert all_output is not None
    with Image.open(all_output) as cleaned:
        cleaned_exif = cleaned.getexif()
        assert 0x010F not in cleaned_exif
        assert 0x8825 not in cleaned_exif
