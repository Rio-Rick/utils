from __future__ import annotations

import gzip
import tarfile
import zipfile
from pathlib import Path

import pytest

from app.core.errors import ToolError
from app.tools.base import InputMode, RunContext, WorkItem
from app.tools.file.archive import _parse_7z_listing


def _creator(services, sources: list[Path], tmp_path: Path, archive_format: str = "zip", **overrides):
    tool = services.plugins.get("file.archive_create")
    assert tool is not None and tool.input_mode is InputMode.MERGE
    directory = tmp_path / f"created-{archive_format.replace('.', '-')}"
    options = tool.resolve_options(
        services,
        overrides={
            "format": archive_format,
            "output.location": "custom",
            "output.directory": str(directory),
            **overrides,
        },
    )
    result = tool.run_item(
        WorkItem(sources[0], extra={"index": 1, "sources": [str(path) for path in sources]}),
        options,
        RunContext(services),
    )
    assert result.primary_output is not None
    return result.primary_output


def _extractor(services, source: Path, output: Path, **overrides):
    tool = services.plugins.get("file.archive_extract")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "output.location": "custom",
            "output.directory": str(output),
            **overrides,
        },
    )
    result = tool.run_item(WorkItem(source), options, RunContext(services))
    assert result.primary_output is not None
    return result


@pytest.mark.parametrize("archive_format", ["zip", "tar", "tar.gz", "tar.bz2", "tar.xz"])
def test_archive_creator_and_extractor_round_trip(services, tmp_path: Path, archive_format: str) -> None:
    source_dir = tmp_path / "input"
    source_dir.mkdir()
    first = source_dir / "one.txt"
    second = source_dir / "two.txt"
    first.write_bytes(b"first file\n")
    second.write_bytes(b"second file" * 100)

    archive_path = _creator(services, [first, second], tmp_path, archive_format)
    assert archive_path.exists() and archive_path.stat().st_size > 0
    output_dir = tmp_path / "unpacked"
    result = _extractor(services, archive_path, output_dir)
    extracted = result.primary_output
    assert extracted is not None
    assert (extracted / first.name).read_bytes() == first.read_bytes()
    assert (extracted / second.name).read_bytes() == second.read_bytes()
    assert result.meta["files"] == 2


def test_archive_creator_can_preserve_relative_paths(services, tmp_path: Path) -> None:
    root = tmp_path / "source"
    nested = root / "subdirectory"
    nested.mkdir(parents=True)
    source = nested / "inside.txt"
    source.write_text("relative path")
    tool = services.plugins.get("file.archive_create")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "format": "zip",
            "include_paths": True,
            "output.location": "custom",
            "output.directory": str(tmp_path / "archive"),
        },
    )
    archive = tool.run_item(
        WorkItem(source, base_dir=root, extra={"index": 1, "sources": [str(source)]}),
        options,
        RunContext(services),
    ).primary_output
    assert archive is not None
    with zipfile.ZipFile(archive) as created:
        assert created.namelist() == ["subdirectory/inside.txt"]
    extracted = _extractor(services, archive, tmp_path / "nested-output").primary_output
    assert extracted is not None
    assert (extracted / "subdirectory" / "inside.txt").read_text() == "relative path"


def test_archive_creator_refuses_to_replace_a_secondary_input(services, tmp_path: Path) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "archive.zip"
    first.write_text("first")
    second.write_bytes(b"selected input must survive")
    tool = services.plugins.get("file.archive_create")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "format": "zip",
            "output.location": "same",
            "output.naming_template": "archive",
            "output.overwrite": "overwrite",
        },
    )
    with pytest.raises(ToolError, match="overwrite an input file"):
        tool.run_item(
            WorkItem(first, extra={"index": 1, "sources": [str(first), str(second)]}),
            options,
            RunContext(services),
        )
    assert second.read_bytes() == b"selected input must survive"


def test_archive_extractor_rejects_traversal_and_tar_links(services, tmp_path: Path) -> None:
    unsafe_zip = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(unsafe_zip, "w") as archive:
        archive.writestr("../escaped.txt", "unsafe")
    with pytest.raises(ToolError, match="Unsafe archive path"):
        _extractor(services, unsafe_zip, tmp_path / "zip-output")
    assert not (tmp_path / "escaped.txt").exists()

    unsafe_tar = tmp_path / "unsafe.tar"
    with tarfile.open(unsafe_tar, "w") as archive:
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../outside"
        archive.addfile(link)
    with pytest.raises(ToolError, match="link or unsupported special file"):
        _extractor(services, unsafe_tar, tmp_path / "tar-output")


def test_optional_7zip_listing_is_parsed_and_validated() -> None:
    listing = """Listing archive: bundle.7z

--
Path = bundle.7z
Type = 7z
Physical Size = 321

----------
Path = folder
Folder = +
Size = 0
Attributes = D drwxr-xr-x

Path = folder/item.txt
Folder = -
Size = 4
Attributes = A -rw-r--r--
"""
    members, total = _parse_7z_listing(listing, max_path_length=4096, max_entries=10, max_bytes=1024)
    assert [(member.path.as_posix(), member.is_dir) for member in members] == [
        ("folder", True),
        ("folder/item.txt", False),
    ]
    assert total == 4


def test_archive_extractor_rolls_back_when_output_contains_a_symlink(services, tmp_path: Path) -> None:
    source = tmp_path / "source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("nested/new.txt", "new")
        archive.writestr("later.txt", "later")
    output = tmp_path / "existing"
    target = output / "source_extracted"
    target.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (target / "nested").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ToolError, match="symbolic link"):
        _extractor(services, source, output, **{"output.overwrite": "overwrite"})
    assert list(outside.iterdir()) == []
    assert not (target / "later.txt").exists()


def test_standalone_gzip_extraction_and_missing_7zip_are_reported(services, tmp_path: Path, monkeypatch) -> None:
    compressed = tmp_path / "message.txt.gz"
    with gzip.open(compressed, "wb") as stream:
        stream.write(b"hello from gzip")
    result = _extractor(services, compressed, tmp_path / "gzip-output")
    extracted = result.primary_output
    assert extracted is not None
    assert (extracted / "message.txt").read_bytes() == b"hello from gzip"

    monkeypatch.setattr(services.deps, "path", lambda _dep_id: None)
    unavailable = tmp_path / "bundle.7z"
    unavailable.write_bytes(b"not a usable archive")
    with pytest.raises(ToolError, match="7-Zip is required"):
        _extractor(services, unavailable, tmp_path / "sevenzip-output")


def test_archive_batch_items_use_separate_staging_directories(services, tmp_path: Path) -> None:
    tool = services.plugins.get("file.archive_extract")
    assert tool is not None
    options = tool.resolve_options(
        services,
        overrides={
            "output.location": "custom",
            "output.directory": str(tmp_path / "output"),
        },
    )
    context = RunContext(services)
    archives = []
    for name in ("first", "second"):
        source = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(f"{name}.txt", name)
        archives.append(source)

    try:
        results = [tool.run_item(WorkItem(source), options, context) for source in archives]
    finally:
        context.cleanup()

    assert [(result.primary_output / f"{name}.txt").read_text() for result, name in zip(results, ("first", "second"), strict=True)] == [
        "first",
        "second",
    ]
