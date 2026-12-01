from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from app.core.errors import ToolError
from app.tools.base import InputMode, RunContext, WorkItem
from app.tools.file import utilities as file_utilities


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


def test_hash_checksum_comparison_duplicate_and_mime_tools(services, tmp_path: Path) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    duplicate = tmp_path / "duplicate.txt"
    first.write_bytes(b"abc")
    second.write_bytes(b"abd")
    shutil.copyfile(first, duplicate)

    _, hashes_path = _run(services, "file.hash", first, tmp_path)
    hashes = json.loads(hashes_path.read_text())["checksums"]
    assert hashes == {
        name: hashlib.new(name, b"abc", usedforsecurity=(name != "md5")).hexdigest()
        for name in ("md5", "sha1", "sha256", "sha512")
    }

    _, checksum_path = _run(
        services,
        "file.checksum_verify",
        first,
        tmp_path,
        {"algorithm": "sha256", "expected": hashes["sha256"]},
    )
    assert json.loads(checksum_path.read_text())["matches"] is True

    compare_tool = services.plugins.get("file.comparison")
    assert compare_tool is not None and compare_tool.input_mode is InputMode.MERGE
    compare_options = compare_tool.resolve_options(
        services,
        overrides={"output.location": "custom", "output.directory": str(tmp_path / "comparison")},
    )
    compare_result = compare_tool.run_item(
        WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
        compare_options,
        RunContext(services),
    )
    comparison = json.loads(compare_result.primary_output.read_text())
    assert comparison["identical"] is False
    assert comparison["first_difference_offset"] == 2

    duplicate_tool = services.plugins.get("file.duplicates")
    assert duplicate_tool is not None
    duplicate_options = duplicate_tool.resolve_options(
        services,
        overrides={"output.location": "custom", "output.directory": str(tmp_path / "duplicates")},
    )
    duplicates = duplicate_tool.run_item(
        WorkItem(first, extra={"index": 1, "sources": [str(first), str(second), str(duplicate)]}),
        duplicate_options,
        RunContext(services),
    )
    report = json.loads(duplicates.primary_output.read_text())
    assert len(report["duplicates"]) == 1
    assert set(report["duplicates"][0]["files"]) == {str(first), str(duplicate)}

    image = tmp_path / "pixel.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    _, mime_path = _run(services, "file.mime", image, tmp_path)
    mime = json.loads(mime_path.read_text())
    assert mime["signature_mime"] == "image/png"
    assert mime["types_match"] is True


def test_comparison_report_refuses_to_replace_a_secondary_input(services, tmp_path: Path) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "first_comparison.json"
    first.write_text("first")
    second.write_text("selected input must survive")
    tool = services.plugins.get("file.comparison")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "output.location": "same",
            "output.overwrite": "overwrite",
        },
    )
    with pytest.raises(ToolError, match="overwrite an input file"):
        tool.run_item(
            WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
            options,
            RunContext(services),
        )
    assert second.read_text() == "selected input must survive"


def test_batch_renamer_checks_collisions_and_preserves_input_files(services, tmp_path: Path) -> None:
    first = tmp_path / "one.txt"
    second = tmp_path / "two.txt"
    first.write_text("first")
    second.write_text("second")
    tool = services.plugins.get("file.batch_renamer")
    assert tool is not None
    work = WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]})
    options = tool.resolve_options(
        services,
        overrides={"template": "renamed_{index:02d}", "extension_case": "uppercase"},
    )
    result = tool.run_item(work, options, RunContext(services))
    assert [path.name for path in result.outputs] == ["renamed_01.TXT", "renamed_02.TXT"]
    assert [path.read_text() for path in result.outputs] == ["first", "second"]
    assert not first.exists() and not second.exists()

    collision = tmp_path / "taken.TXT"
    collision.write_text("keep")
    third = tmp_path / "three.txt"
    third.write_text("unchanged")
    colliding_options = tool.resolve_options(services, overrides={"template": "taken", "extension_case": "uppercase"})
    with pytest.raises(ToolError, match="already exists"):
        tool.run_item(WorkItem(third), colliding_options, RunContext(services))
    assert third.read_text() == "unchanged"
    assert collision.read_text() == "keep"


def test_batch_renamer_rolls_back_after_a_publish_failure(services, tmp_path: Path, monkeypatch) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first contents")
    second.write_text("second contents")
    tool = services.plugins.get("file.batch_renamer")
    assert tool is not None
    options = tool.resolve_options(services, overrides={"template": "renamed_{index:02d}"})
    real_replace = os.replace
    calls = 0

    def fail_second_publish(source, destination):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("forced publish failure")
        return real_replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(file_utilities.os, "replace", fail_second_publish)
        with pytest.raises(ToolError, match="forced publish failure"):
            tool.run_item(
                WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
                options,
                RunContext(services),
            )

    assert first.read_text() == "first contents"
    assert second.read_text() == "second contents"
    assert not list(tmp_path.glob("renamed_*.txt"))
    assert not list(tmp_path.glob(".lmt-rename-*"))


def test_folder_size_analyzer_requires_a_path_and_reports_sizes(services, tmp_path: Path) -> None:
    tool = services.plugins.get("file.folder_size")
    assert tool is not None
    options = tool.resolve_options(services)
    with pytest.raises(ToolError, match="Choose a folder"):
        tool.run_item(WorkItem(label=tool.name), options, RunContext(services))

    (tmp_path / "a.txt").write_bytes(b"123")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "b.txt").write_bytes(b"12345")
    scan_options = tool.resolve_options(
        services,
        overrides={
            "folder": str(tmp_path),
            "recursive": True,
            "largest_count": 1,
            "output.location": "custom",
            "output.directory": str(tmp_path / "reports"),
        },
    )
    result = tool.run_item(WorkItem(label=tool.name), scan_options, RunContext(services))
    report = json.loads(result.primary_output.read_text())
    assert report["file_count"] == 2
    assert report["total_bytes"] == 8
    assert Path(report["largest_files"][0]["path"]).name == "b.txt"


def test_folder_size_analyzer_rejects_a_symlink_root_and_keeps_only_requested_largest_files(services, tmp_path: Path) -> None:
    tool = services.plugins.get("file.folder_size")
    assert tool is not None
    source = tmp_path / "source"
    source.mkdir()
    for name, size in (("small.txt", 1), ("medium.txt", 3), ("large.txt", 5)):
        (source / name).write_bytes(b"x" * size)
    (source / "nested").mkdir()
    link = tmp_path / "linked"
    link.symlink_to(source, target_is_directory=True)
    with pytest.raises(ToolError, match="not a readable folder"):
        tool.run_item(
            WorkItem(label=tool.name),
            tool.resolve_options(services, overrides={"folder": str(link)}),
            RunContext(services),
        )

    options = tool.resolve_options(
        services,
        overrides={
            "folder": str(source),
            "recursive": False,
            "largest_count": 1,
            "output.location": "custom",
            "output.directory": str(tmp_path / "reports"),
        },
    )
    result = tool.run_item(WorkItem(label=tool.name), options, RunContext(services))
    report = json.loads(result.primary_output.read_text())
    assert report["directory_count"] == 1
    assert [Path(entry["path"]).name for entry in report["largest_files"]] == ["large.txt"]


def test_folder_size_analyzer_bounds_scan_error_details(services, tmp_path: Path, monkeypatch) -> None:
    tool = services.plugins.get("file.folder_size")
    assert tool is not None
    folder = tmp_path / "source"
    folder.mkdir()

    def failing_walk(_path, *, onerror, **_kwargs):
        for index in range(50):
            onerror(OSError(f"problem-{index}"))
        yield str(folder), [], []

    monkeypatch.setattr(file_utilities.os, "walk", failing_walk)
    options = tool.resolve_options(services, overrides={"folder": str(folder)})
    with pytest.raises(ToolError, match="could not be scanned completely") as caught:
        tool.run_item(WorkItem(label=tool.name), options, RunContext(services))

    assert caught.value.detail is not None
    assert len(caught.value.detail.splitlines()) == 20


def test_batch_renamer_rejects_a_collision_with_an_unchanged_selected_source(services, tmp_path: Path) -> None:
    lower = tmp_path / "report.txt"
    upper = tmp_path / "report.TXT"
    lower.write_text("lower")
    upper.write_text("upper")
    tool = services.plugins.get("file.batch_renamer")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={"template": "{name}", "extension_case": "uppercase"},
    )
    with pytest.raises(ToolError, match="already exists"):
        tool.run_item(
            WorkItem(lower, extra={"index": 1, "sources": [str(lower), str(upper)]}),
            options,
            RunContext(services),
        )
    assert lower.read_text() == "lower"
    assert upper.read_text() == "upper"


def test_checksum_settings_can_open_with_an_empty_default(services, tmp_path: Path) -> None:
    tool = services.plugins.get("file.checksum_verify")
    assert tool is not None
    options = tool.resolve_options(services)
    source = tmp_path / "input.bin"
    source.write_bytes(b"content")
    with pytest.raises(ToolError, match="Enter the expected checksum"):
        tool.run_item(WorkItem(source), options, RunContext(services))
