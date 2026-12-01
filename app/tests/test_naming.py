from __future__ import annotations

import os
import threading
from datetime import datetime
from pathlib import Path

import pytest

from app.core.errors import ToolError
from app.core.naming import (
    OutputPlanner,
    check_template,
    render_template,
    sanitize_filename,
    template_fields,
)


def test_sanitize_removes_separators_and_dots():
    assert sanitize_filename("../../etc/passwd") == "etcpasswd"
    assert sanitize_filename("a/b\\c:d") == "abcd"
    assert sanitize_filename("  ..hidden.. ") == "hidden"
    assert sanitize_filename("") == "output"
    assert sanitize_filename("\x00\x01") == "output"
    assert sanitize_filename("con") == "_con"


def test_sanitize_limits_utf8_length():
    result = sanitize_filename("é" * 500)
    assert len(result.encode()) <= 200
    assert result  # still valid text


def test_render_template_basic_and_padding():
    fields = {"name": "photo", "index": 7, "width": 640}
    assert render_template("{name}_{width}", fields) == "photo_640"
    assert render_template("{name}-{index:03d}", fields) == "photo-007"
    assert render_template("{index:3d}", fields) == "  7"


def test_render_template_evaluates_callable_fields_lazily():
    calls: list[str] = []

    def width() -> int:
        calls.append("width")
        return 640

    fields = {"name": "photo", "width": width}
    assert render_template("{name}", fields) == "photo"
    assert calls == []  # not used by the template, so never computed
    assert render_template("{name}_{width:05d}", fields) == "photo_00640"
    assert calls == ["width"]


@pytest.mark.parametrize(
    "template",
    ["{name.__class__}", "{name!r}", "{0}", "{name[0]}", "{missing}", "{", "{name:>10}", "{__import__}"],
)
def test_render_template_rejects_unsafe_or_unknown(template):
    with pytest.raises(ToolError):
        render_template(template, {"name": "x", "index": 1})


def test_plan_subfolder_and_rename(tmp_path: Path):
    src = tmp_path / "pic.png"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="subfolder", subfolder_name="out", overwrite="rename")
    first = planner.plan(src, "webp")
    second = planner.plan(src, "webp")
    assert first.path == tmp_path / "out" / "pic.webp"
    assert second.path == tmp_path / "out" / "pic (1).webp"
    assert first.path.exists() and second.path.exists()  # reserved


def test_plan_never_targets_the_source(tmp_path: Path):
    src = tmp_path / "pic.png"
    src.write_bytes(b"x")
    for mode in ("rename", "overwrite", "skip"):
        planner = OutputPlanner(location="same", overwrite=mode)
        target = planner.plan(src, "png")
        assert target.path != src
        assert not target.skip
        target.discard()


def test_plan_overwrite_and_skip(tmp_path: Path):
    src = tmp_path / "a.png"
    src.write_bytes(b"x")
    existing = tmp_path / "out" / "a.jpg"
    existing.parent.mkdir()
    existing.write_bytes(b"old")
    over = OutputPlanner(location="subfolder", subfolder_name="out", overwrite="overwrite").plan(src, "jpg")
    assert over.path == existing and not over.skip and not over.reserved
    skip = OutputPlanner(location="subfolder", subfolder_name="out", overwrite="skip").plan(src, "jpg")
    assert skip.skip and skip.path == existing
    assert existing.read_bytes() == b"old"


def test_discard_removes_empty_placeholder_only(tmp_path: Path):
    src = tmp_path / "a.png"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="same")
    with pytest.raises(RuntimeError):
        with planner.plan(src, "jpg") as target:
            path = target.path
            assert path.exists()
            raise RuntimeError("boom")
    assert not path.exists()

    target = planner.plan(src, "jpg")
    target.path.write_bytes(b"data")
    target.discard()
    assert target.path.exists()


def test_custom_directory_and_structure(tmp_path: Path):
    base = tmp_path / "in"
    (base / "sub").mkdir(parents=True)
    src = base / "sub" / "x.png"
    src.write_bytes(b"x")
    out = tmp_path / "result"
    planner = OutputPlanner(location="custom", directory=str(out), preserve_structure=True)
    assert planner.plan(src, "jpg", base_dir=base).path == out / "sub" / "x.jpg"
    flat = OutputPlanner(location="custom", directory=str(out), preserve_structure=False)
    assert flat.plan(src, "jpg", base_dir=base).path == out / "x.jpg"


def test_subfolder_is_rooted_at_the_dropped_folder(tmp_path: Path):
    base = tmp_path / "photos"
    (base / "2024").mkdir(parents=True)
    src = base / "2024" / "x.png"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="subfolder", subfolder_name="converted", preserve_structure=True)
    assert planner.plan(src, "webp", base_dir=base).path == base / "converted" / "2024" / "x.webp"


def test_custom_without_directory_uses_fallback(tmp_path: Path):
    src = tmp_path / "x.png"
    src.write_bytes(b"x")
    fallback = tmp_path / "fb"
    planner = OutputPlanner(location="custom", directory="", fallback_directory=str(fallback))
    assert planner.plan(src, "jpg").path == fallback / "x.jpg"


def test_template_fields_and_traversal_is_neutralised(tmp_path: Path):
    src = tmp_path / "x.png"
    src.write_bytes(b"x")
    stamp = datetime(2024, 5, 6, 7, 8, 9)
    planner = OutputPlanner(location="same", template="{name}_{width}x{height}_{date}_{index:03d}")
    target = planner.plan(src, "jpg", {"width": 10, "height": 20}, index=4, now=stamp)
    assert target.path.name == "x_10x20_2024-05-06_004.jpg"

    evil = OutputPlanner(location="same", template="../../{name}")
    assert evil.plan(src, "jpg").path.parent == tmp_path


def test_parallel_reservations_never_collide(tmp_path: Path):
    src = tmp_path / "x.png"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="same", overwrite="rename")
    paths: list[Path] = []
    lock = threading.Lock()

    def worker() -> None:
        target = planner.plan(src, "jpg")
        with lock:
            paths.append(target.path)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(paths)) == 16


def test_plan_dir_renames_by_default(tmp_path: Path):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="same", overwrite="rename")
    a = planner.plan_dir(src, "movie_frames")
    b = planner.plan_dir(src, "movie_frames")
    assert a.path != b.path and a.path.is_dir() and b.path.is_dir()
    assert b.path.name == "movie_frames (1)"
    assert a.reserved and not a.skip


def test_plan_dir_overwrite_reuses_and_skip_leaves_it_alone(tmp_path: Path):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x")
    existing = tmp_path / "movie_frames"
    existing.mkdir()
    (existing / "keep.txt").write_text("kept")

    reused = OutputPlanner(location="same", overwrite="overwrite").plan_dir(src, "movie_frames")
    assert reused.path == existing and not reused.skip and not reused.reserved

    skipped = OutputPlanner(location="same", overwrite="skip").plan_dir(src, "movie_frames")
    assert skipped.path == existing and skipped.skip
    assert not (tmp_path / "movie_frames (1)").exists(), "nothing new was created"

    fresh = OutputPlanner(location="same", overwrite="skip").plan_dir(src, "other_frames")
    assert not fresh.skip and fresh.path.is_dir()


def test_plan_dir_overwrite_discards_new_folder_when_the_job_fails(tmp_path: Path):
    source = tmp_path / "movie.mp4"
    source.write_bytes(b"x")
    target = OutputPlanner(location="same", overwrite="overwrite").plan_dir(source, "fresh_frames")
    assert target.reserved

    with pytest.raises(RuntimeError), target:
        raise RuntimeError("processing failed")

    assert not target.path.exists()


def test_plan_dir_overwrite_rejects_symlinked_output_folder(tmp_path: Path):
    source = tmp_path / "movie.mp4"
    source.write_bytes(b"x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "linked_frames").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ToolError, match="symbolic link"):
        OutputPlanner(location="same", overwrite="overwrite").plan_dir(source, "linked_frames")
    assert list(outside.iterdir()) == []


def test_plan_dir_name_taken_by_a_file(tmp_path: Path):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x")
    (tmp_path / "movie_frames").write_text("a file")
    with pytest.raises(ToolError, match="not a folder"):
        OutputPlanner(location="same", overwrite="overwrite").plan_dir(src, "movie_frames")
    renamed = OutputPlanner(location="same", overwrite="rename").plan_dir(src, "movie_frames")
    assert renamed.path.name == "movie_frames (1)"


def test_plan_dir_renders_the_folder_template(tmp_path: Path):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x")
    target = OutputPlanner(location="same").plan_dir(src, "{name}_{format}_{index:02d}", {"format": "jpg"}, index=3)
    assert target.path == tmp_path / "movie_jpg_03"
    with pytest.raises(ToolError, match="Unknown naming template field"):
        OutputPlanner(location="same").plan_dir(src, "{name}_{nope}")


def test_plan_dir_discards_an_empty_folder_on_error_but_keeps_content(tmp_path: Path):
    src = tmp_path / "movie.mp4"
    src.write_bytes(b"x")
    planner = OutputPlanner(location="same", overwrite="rename")
    with pytest.raises(RuntimeError), planner.plan_dir(src, "empty_frames") as target:
        empty = target.path
        raise RuntimeError("boom")
    assert not empty.exists()

    with pytest.raises(RuntimeError), planner.plan_dir(src, "full_frames") as target:
        full = target.path
        (full / "0001.jpg").write_bytes(b"x")
        raise RuntimeError("boom")
    assert (full / "0001.jpg").exists(), "rmdir only removes empty folders"


def test_check_template_accepts_known_fields_and_rejects_the_rest():
    check_template("{name}_{index:03d}_{date}")
    check_template("{name}_p{page:02d}", {"page": 1})
    with pytest.raises(ToolError, match="Unknown naming template field"):
        check_template("{name}_{page}")
    with pytest.raises(ToolError, match="not allowed"):
        check_template("{name:03d}", {"page": 1})
    with pytest.raises(ToolError):
        check_template("{name.__class__}")


def test_template_fields_lists_the_names_a_template_uses():
    assert template_fields("{name}_{index:03d}_{name}") == {"name", "index"}
    assert template_fields("plain text, {{literal}}") == frozenset()
    assert template_fields("{broken") == frozenset()


def test_unwritable_output_dir_is_a_tool_error(tmp_path: Path):
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    src = tmp_path / "x.png"
    src.write_bytes(b"x")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        planner = OutputPlanner(location="custom", directory=str(locked / "inner"))
        with pytest.raises(ToolError):
            planner.plan(src, "jpg")
    finally:
        locked.chmod(0o700)


def test_from_options_reads_prefixed_keys(tmp_path: Path):
    planner = OutputPlanner.from_options(
        {
            "output.location": "custom",
            "output.directory": str(tmp_path),
            "output.naming_template": "{name}_x",
            "output.overwrite": "skip",
            "output.subfolder_name": "a/b",
            "output.preserve_structure": False,
        }
    )
    assert planner.location == "custom"
    assert planner.template == "{name}_x"
    assert planner.overwrite == "skip"
    assert planner.subfolder_name == "ab"
    assert planner.preserve_structure is False
