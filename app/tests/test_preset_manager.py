from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.preset_manager import PRESET_FORMAT, PresetError, PresetManager


def manager(user_dir: Path) -> PresetManager:
    return PresetManager(user_dir / "presets.json", Path(__file__).parents[1] / "presets" / "defaults.json")


def test_builtin_presets_have_defaults_for_core_media_tools(user_dir: Path) -> None:
    presets = manager(user_dir)

    assert presets.default_id("image.converter") == "builtin.image.webp-high"
    assert presets.default_id("video.converter") == "builtin.video.1080p-h264"
    assert presets.default_id("video.contact_sheet") == "builtin.contact-sheet.readable-3x3"
    assert presets.default_id("audio.converter") == "builtin.audio.high"
    assert len(presets.list("image.converter")) == 4


def test_readable_contact_sheet_preset_preserves_more_detail(user_dir: Path) -> None:
    presets = manager(user_dir)

    readable = presets.get("builtin.contact-sheet.readable-3x3")
    dense = presets.get("builtin.contact-sheet.10x10")
    assert readable is not None and readable.is_default
    assert readable.options == {
        "extract.mode": "count",
        "extract.count": 9,
        "grid.columns": 3,
        "grid.rows": 3,
        "thumb.width": 960,
        "format": "png",
    }
    assert dense is not None and dense.options["thumb.width"] == 320


def test_custom_preset_crud_and_default_selection(services, user_dir: Path) -> None:
    presets = manager(user_dir)
    tool = services.plugins.get("image.converter")
    assert tool is not None

    created = presets.create(tool, "My WebP", {"format": "webp", "quality": 88})
    assert created.options["quality"] == 88
    assert presets.get(created.id) is not None
    presets.set_default(tool.id, created.id)
    assert presets.default_id(tool.id) == created.id
    assert next(item for item in presets.list(tool.id) if item.id == created.id).is_default

    updated = presets.update(created.id, tool, "Updated WebP", {"format": "webp", "quality": 90})
    assert updated.name == "Updated WebP"
    assert updated.options["quality"] == 90
    duplicate = presets.duplicate(updated.id, "Copy")
    assert duplicate.id != updated.id
    assert duplicate.options == updated.options
    presets.delete(updated.id)
    assert presets.get(updated.id) is None
    assert presets.default_id(tool.id) == "builtin.image.webp-high"

    reloaded = manager(user_dir)
    assert [preset.name for preset in reloaded.list(tool.id) if not preset.builtin] == ["Copy"]


def test_preset_options_are_validated_and_unknown_keys_rejected(services, user_dir: Path) -> None:
    presets = manager(user_dir)
    tool = services.plugins.get("image.converter")
    assert tool is not None

    with pytest.raises(PresetError, match="Unknown option"):
        presets.create(tool, "Bad", {"not_a_setting": 1})
    with pytest.raises(PresetError, match="Invalid settings"):
        presets.create(tool, "Bad", {"quality": 101})
    assert not (user_dir / "presets.json").exists()


def test_export_and_import_roundtrip_validates_whole_bundle(services, user_dir: Path, tmp_path: Path) -> None:
    presets = manager(user_dir)
    tool = services.plugins.get("image.converter")
    assert tool is not None
    created = presets.create(tool, "Portable preset", {"format": "jpeg", "quality": 81})
    exported = presets.export_file(created.id, tmp_path / "export.json")

    target = manager(tmp_path / "other-user")
    imported = target.import_file(exported, {item.id: item for item in services.plugins.all_tools()})
    assert len(imported) == 1
    assert imported[0].name == "Portable preset"
    assert imported[0].options["quality"] == 81

    bundle = json.loads(exported.read_text())
    assert bundle["format"] == PRESET_FORMAT
    bundle["presets"][0]["options"]["quality"] = 101
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps(bundle))
    with pytest.raises(PresetError, match="Invalid settings"):
        target.import_file(invalid, {item.id: item for item in services.plugins.all_tools()})
    assert len(target.list("image.converter")) == 5


def test_corrupt_user_file_is_preserved_and_blocks_writes(user_dir: Path) -> None:
    path = user_dir / "presets.json"
    original = "{ this is not valid json"
    path.write_text(original)
    presets = manager(user_dir)

    assert presets.load_error
    assert path.read_text() == original
    with pytest.raises(PresetError, match="left unchanged"):
        presets.set_default("image.converter", "builtin.image.webp-high")
    assert path.read_text() == original
