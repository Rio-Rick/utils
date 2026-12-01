"""Batch file inspection, comparison, hashing and safe renaming tools."""

from __future__ import annotations

import hashlib
import heapq
import mimetypes
import os
import stat
import uuid
from collections import defaultdict
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.config_schema import Kind, Setting
from app.core.errors import Cancelled, ToolError
from app.core.formatting import human_size
from app.core.naming import (
    OutputPlanner,
    check_template,
    guard_output_sources,
    render_template,
    sanitize_filename,
    standard_fields,
)
from app.tools.base import (
    BatchTool,
    Category,
    InputMode,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
    standalone_output_target,
)
from app.tools.output import write_json_target

_HASH_ALGORITHMS = ("md5", "sha1", "sha256", "sha512")
_CHUNK_SIZE = 1024 * 1024


def _file_target(options: Mapping[str, Any], ctx: RunContext, item: WorkItem, extension: str, name: str):
    source = item.source
    planner = OutputPlanner.from_options(
        options,
        fallback_directory=str(ctx.services.config.get("app", "directories.output", "") or ""),
    )
    target = planner.plan(
        source,
        extension,
        {"name": name},
        base_dir=item.base_dir,
        index=int(item.extra.get("index", 1)),
    )
    guard_output_sources(target, item.sources)
    return target


def _digest(path: Path, algorithms: tuple[str, ...], ctx: RunContext, *, progress: bool = True) -> dict[str, str]:
    try:
        size = path.stat().st_size
        digests = {name: hashlib.new(name, usedforsecurity=(name != "md5")) for name in algorithms}
        processed = 0
        with path.open("rb") as stream:
            while True:
                ctx.control.check()
                chunk = stream.read(_CHUNK_SIZE)
                if not chunk:
                    break
                for digest in digests.values():
                    digest.update(chunk)
                processed += len(chunk)
                if progress and size:
                    ctx.progress(processed / size, f"Hashing {path.name}")
    except (OSError, ValueError) as exc:
        raise ToolError(f"Cannot hash {path.name}: {exc}") from exc
    return {name: digest.hexdigest() for name, digest in digests.items()}


def _sniff_mime(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            head = stream.read(4096)
    except OSError as exc:
        raise ToolError(f"Cannot inspect {path.name}: {exc.strerror or exc}") from exc
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"BM"):
        return "image/bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"PK\x03\x04"):
        return "application/zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "application/x-7z-compressed"
    if head.startswith(b"Rar!\x1a\x07"):
        return "application/vnd.rar"
    if head.startswith(b"\x1f\x8b"):
        return "application/gzip"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if head.startswith(b"OggS"):
        return "application/ogg"
    if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        return "audio/mpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "video/mp4"
    if head.startswith(b"\x7fELF"):
        return "application/x-elf"
    if head.startswith(b"SQLite format 3\x00"):
        return "application/vnd.sqlite3"
    if head and b"\x00" not in head:
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            return "text/plain"
    return "application/octet-stream"


@register_tool
class FileHashGenerator(BatchTool):
    """Generate standard cryptographic checksums in one streaming pass."""

    id = "file.hash"
    name = "File Hash Generator"
    description = "Calculate MD5, SHA-1, SHA-256 and SHA-512 checksums without loading a file into memory."
    category = Category.FILE
    icon = "hash"
    keywords = ("file", "hash", "checksum", "md5", "sha1", "sha256", "sha512")
    config_domain = "file"
    config_section = "hash"
    config_title = "File tools"
    options = output_settings()
    order = 10

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None or not source.is_file():
            raise ToolError("Select a regular file to hash")
        checksums = _digest(source, _HASH_ALGORITHMS, ctx)
        target = _file_target(options, ctx, item, "json", f"{source.stem}_hashes")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, {"file": source.name, "size_bytes": source.stat().st_size, "checksums": checksums}, ctx)
        return ItemResult(outputs=[target.path], message=f"SHA-256 {checksums['sha256'][:16]}… · four checksums")


@register_tool
class ChecksumVerifier(BatchTool):
    """Compare file contents with a user-supplied checksum."""

    id = "file.checksum_verify"
    name = "Checksum Verification"
    description = "Verify files against a supplied MD5, SHA-1, SHA-256 or SHA-512 checksum."
    category = Category.FILE
    icon = "check"
    keywords = ("file", "checksum", "verify", "hash", "integrity")
    config_domain = "file"
    config_section = "checksum_verify"
    config_title = "File tools"
    options = (
        Setting("algorithm", Kind.CHOICE, "sha256", "Algorithm", choices=_HASH_ALGORITHMS, group="Verification"),
        Setting("expected", Kind.TEXT, "", "Expected checksum", group="Verification"),
        *output_settings(),
    )
    order = 20

    def check_options(self, options: Mapping[str, Any]) -> None:
        expected = str(options["expected"]).strip()
        if not expected:
            return
        if any(char not in "0123456789abcdefABCDEF" for char in expected):
            raise ToolError("The expected checksum must contain hexadecimal characters only")
        expected_length = hashlib.new(str(options["algorithm"]), usedforsecurity=False).digest_size * 2
        if len(expected) != expected_length:
            raise ToolError(f"{options['algorithm'].upper()} checksums must contain {expected_length} hexadecimal characters")

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None or not source.is_file():
            raise ToolError("Select a regular file to verify")
        algorithm = str(options["algorithm"])
        expected = str(options["expected"]).strip().lower()
        if not expected:
            raise ToolError("Enter the expected checksum")
        actual = _digest(source, (algorithm,), ctx)[algorithm]
        matches = actual.lower() == expected
        target = _file_target(options, ctx, item, "json", f"{source.stem}_checksum")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(
                target,
                {"file": source.name, "algorithm": algorithm, "expected": expected, "actual": actual, "matches": matches},
                ctx,
            )
        return ItemResult(outputs=[target.path], message="Checksum matches" if matches else "Checksum does not match", meta={"matches": matches})


@register_tool
class FileSizeAnalyzer(BatchTool):
    """Report a file's size and timestamps."""

    id = "file.size"
    name = "File Size Analyzer"
    description = "Show exact and human-readable size, timestamps and extension for each file."
    category = Category.FILE
    icon = "info"
    keywords = ("file", "size", "analyzer", "storage")
    config_domain = "file"
    config_section = "size"
    config_title = "File tools"
    options = output_settings()
    order = 30

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("Select a file")
        try:
            stat_result = source.stat()
        except OSError as exc:
            raise ToolError(f"Cannot inspect {source.name}: {exc.strerror or exc}") from exc
        record = {
            "file": source.name,
            "path": str(source),
            "extension": source.suffix.lower(),
            "size_bytes": stat_result.st_size,
            "size_human": human_size(stat_result.st_size),
            "modified_utc": datetime.fromtimestamp(stat_result.st_mtime, UTC).isoformat(),
            "is_symlink": source.is_symlink(),
        }
        target = _file_target(options, ctx, item, "json", f"{source.stem}_size")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=record["size_human"])


@register_tool
class FolderSizeAnalyzer(BatchTool):
    """Recursively report a folder's file count and largest entries."""

    id = "file.folder_size"
    name = "Folder Size Analyzer"
    description = "Analyze total bytes and the largest files in a folder without following symlinks."
    category = Category.FILE
    icon = "folder"
    keywords = ("folder", "directory", "size", "analyzer", "storage")
    config_domain = "file"
    config_section = "folder_size"
    config_title = "File tools"
    input_mode = InputMode.NONE
    accepts_folders = False
    options = (
        Setting("folder", Kind.DIR, "", "Folder to scan", group="Input"),
        Setting("recursive", Kind.BOOL, True, "Include sub-folders", group="Scan"),
        Setting("largest_count", Kind.INT, 10, "Largest files to list", minimum=0, maximum=100, group="Report"),
        *output_settings(),
    )
    order = 40

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        del item
        folder_text = str(options["folder"]).strip()
        if not folder_text:
            raise ToolError("Choose a folder to analyze")
        folder = Path(folder_text).expanduser()
        if folder.is_symlink() or not folder.is_dir():
            raise ToolError(f"{folder} is not a readable folder")
        total_bytes = file_count = directory_count = 0
        largest_count = int(options["largest_count"])
        largest: list[tuple[int, str, Path]] = []
        errors: list[str] = []
        ctx.progress(0, "Scanning folder")

        def remember_error(message: str) -> None:
            if len(errors) < 20:
                errors.append(message)

        def on_error(exc: OSError) -> None:
            remember_error(str(exc))

        for root, directories, filenames in os.walk(folder, topdown=True, followlinks=False, onerror=on_error):
            ctx.control.check()
            root_path = Path(root)
            directories[:] = [name for name in directories if not (root_path / name).is_symlink()]
            directory_count += len(directories)
            if not options["recursive"]:
                directories.clear()
            for name in filenames:
                ctx.control.check()
                path = root_path / name
                try:
                    info = path.stat(follow_symlinks=False)
                except OSError as exc:
                    remember_error(f"{path}: {exc}")
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                file_count += 1
                total_bytes += info.st_size
                if largest_count:
                    heapq.heappush(largest, (info.st_size, str(path), path))
                    if len(largest) > largest_count:
                        heapq.heappop(largest)
                if file_count % 100 == 0:
                    ctx.progress(0, f"Scanned {file_count:,} files")
        if errors:
            raise ToolError(
                "The folder could not be scanned completely",
                detail="\n".join(errors),
                hint="Check folder permissions and try again.",
            )
        largest.sort(reverse=True)
        record = {
            "folder": str(folder.resolve()),
            "recursive": bool(options["recursive"]),
            "file_count": file_count,
            "directory_count": directory_count,
            "total_bytes": total_bytes,
            "total_human": human_size(total_bytes),
            "largest_files": [
                {"path": str(path), "size_bytes": size, "size_human": human_size(size)}
                for size, _path_text, path in largest
            ],
        }
        ctx.progress(0.9, "Writing report")
        target = standalone_output_target(options, ctx.services, "json", name="folder_size")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        ctx.progress(1, "Finished")
        return ItemResult(outputs=[target.path], message=f"{file_count:,} files · {human_size(total_bytes)}")


@register_tool
class MimeTypeInspector(BatchTool):
    """Compare filename-derived MIME types with safe signature checks."""

    id = "file.mime"
    name = "MIME Type Inspector"
    description = "Inspect the guessed MIME type and common file signatures."
    category = Category.FILE
    icon = "search"
    keywords = ("file", "mime", "type", "signature", "inspect")
    config_domain = "file"
    config_section = "mime"
    config_title = "File tools"
    options = output_settings()
    order = 50

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        source = item.source
        if source is None:
            raise ToolError("Select a file")
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise ToolError(f"Cannot inspect {source.name}: {exc.strerror or exc}") from exc
        guessed, encoding = mimetypes.guess_type(source.name)
        actual = _sniff_mime(source)
        record = {
            "file": source.name,
            "extension": source.suffix.lower(),
            "guessed_mime": guessed or "application/octet-stream",
            "signature_mime": actual,
            "types_match": guessed == actual,
            "content_encoding": encoding,
            "size_bytes": size,
        }
        target = _file_target(options, ctx, item, "json", f"{source.stem}_mime")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        return ItemResult(outputs=[target.path], message=actual)


@register_tool
class FileComparison(BatchTool):
    """Compare two files byte for byte with bounded memory."""

    id = "file.comparison"
    name = "File Comparison"
    description = "Compare two files exactly and report their first differing byte."
    category = Category.FILE
    icon = "compare"
    keywords = ("file", "compare", "difference", "binary")
    config_domain = "file"
    config_section = "comparison"
    config_title = "File tools"
    input_mode = InputMode.MERGE
    options = output_settings()
    order = 60

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) != 2:
            raise ToolError("Select exactly two files to compare")
        first, second = sources
        try:
            first_size, second_size = first.stat().st_size, second.stat().st_size
            same = True
            first_difference: int | None = None
            compared = 0
            with first.open("rb") as a, second.open("rb") as b:
                while True:
                    ctx.control.check()
                    left, right = a.read(_CHUNK_SIZE), b.read(_CHUNK_SIZE)
                    if left != right:
                        same = False
                        limit = min(len(left), len(right))
                        mismatch = next((index for index in range(limit) if left[index] != right[index]), None)
                        first_difference = compared + mismatch if mismatch is not None else compared + limit
                        break
                    if not left:
                        break
                    compared += len(left)
                    if first_size:
                        ctx.progress(min(1.0, compared / max(first_size, second_size)), "Comparing files")
        except OSError as exc:
            raise ToolError(f"Cannot compare files: {exc.strerror or exc}") from exc
        record = {
            "files": [str(first), str(second)],
            "identical": same and first_size == second_size,
            "size_bytes": [first_size, second_size],
            "first_difference_offset": first_difference,
        }
        target = _file_target(options, ctx, item, "json", f"{first.stem}_comparison")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, record, ctx)
        identical = bool(record["identical"])
        return ItemResult(outputs=[target.path], message="Files are identical" if identical else "Files differ", meta={"identical": identical})


@register_tool
class DuplicateFileFinder(BatchTool):
    """Group files with identical bytes by streaming SHA-256."""

    id = "file.duplicates"
    name = "Duplicate File Finder"
    description = "Find byte-identical files in a batch using size checks and streaming SHA-256."
    category = Category.FILE
    icon = "copy"
    keywords = ("file", "duplicate", "deduplicate", "same")
    config_domain = "file"
    config_section = "duplicates"
    config_title = "File tools"
    input_mode = InputMode.MERGE
    options = output_settings()
    order = 70

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if len(sources) < 2:
            raise ToolError("Add at least two files to search for duplicates")
        by_size: dict[int, list[Path]] = defaultdict(list)
        for source in sources:
            ctx.control.check()
            try:
                by_size[source.stat().st_size].append(source)
            except OSError as exc:
                raise ToolError(f"Cannot inspect {source.name}: {exc.strerror or exc}") from exc
        groups: dict[str, list[str]] = defaultdict(list)
        candidates = [paths for paths in by_size.values() if len(paths) > 1]
        total = sum(len(paths) for paths in candidates)
        processed = 0
        for paths in candidates:
            for source in paths:
                digest = _digest(source, ("sha256",), ctx, progress=False)["sha256"]
                groups[digest].append(str(source))
                processed += 1
                ctx.progress(processed / total if total else 1, f"Checking {source.name}")
        duplicates = [{"sha256": key, "files": paths} for key, paths in groups.items() if len(paths) > 1]
        target = _file_target(options, ctx, item, "json", "duplicate_files")
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            write_json_target(target, {"files_scanned": len(sources), "duplicates": duplicates}, ctx)
        return ItemResult(outputs=[target.path], message=f"{len(duplicates)} duplicate group(s)")


@register_tool
class BatchFileRenamer(BatchTool):
    """Rename a group of files using a safe, validated name template."""

    id = "file.batch_renamer"
    name = "Batch File Renamer"
    description = "Rename selected files with a filename template and collision checks."
    category = Category.FILE
    icon = "edit"
    keywords = ("file", "rename", "batch", "template")
    config_domain = "file"
    config_section = "batch_renamer"
    config_title = "File tools"
    input_mode = InputMode.MERGE
    options = (
        Setting("template", Kind.STR, "{name}_{index:03d}", "New name template", "Available: {name}, {ext}, {index}, {date}, {time}, {datetime}, {parent}.", group="Rename"),
        Setting("extension_case", Kind.CHOICE, "keep", "Extension case", choices=("keep", "lowercase", "uppercase"), group="Rename"),
        Setting("start_index", Kind.INT, 1, "First index", minimum=0, maximum=1_000_000, group="Rename"),
    )
    order = 80

    def check_options(self, options: Mapping[str, Any]) -> None:
        check_template(str(options["template"]))

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        sources = item.sources
        if not sources:
            raise ToolError("Select at least one file to rename")
        if len(set(sources)) != len(sources):
            raise ToolError("The same file appears more than once in the selection")
        resolved_sources: dict[Path, Path] = {}
        destinations: dict[Path, Path] = {}
        start = int(options["start_index"])
        for offset, source in enumerate(sources):
            if source.is_symlink() or not source.is_file():
                raise ToolError(f"{source.name} is not a regular file", hint="Symlinks and folders are not renamed.")
            try:
                resolved_sources[source] = source.resolve(strict=True)
            except OSError as exc:
                raise ToolError(f"Cannot access {source.name}: {exc.strerror or exc}") from exc
            fields = standard_fields(source, source.suffix.lstrip("."), start + offset)
            stem = sanitize_filename(render_template(str(options["template"]), fields))
            suffix = source.suffix
            if options["extension_case"] == "lowercase":
                suffix = suffix.lower()
            elif options["extension_case"] == "uppercase":
                suffix = suffix.upper()
            destinations[source] = source.with_name(stem + suffix)

        changed = {source: destination for source, destination in destinations.items() if source != destination}
        if not changed:
            return ItemResult(outputs=list(sources), message="No names changed")
        if len(set(changed.values())) != len(changed):
            raise ToolError("The rename template produces duplicate filenames", hint="Include {index} to make names unique.")
        changed_source_real = {resolved_sources[source] for source in changed}
        for destination in changed.values():
            if destination.is_symlink():
                raise ToolError(f"{destination.name} conflicts with a symbolic link")
            if destination.exists() and destination.resolve(strict=True) not in changed_source_real:
                raise ToolError(f"{destination.name} already exists", hint="Choose a different template or remove the conflicting file.")

        staged: dict[Path, Path] = {}
        published: dict[Path, Path] = {}
        reserved: set[Path] = set()
        try:
            for index, source in enumerate(changed, start=1):
                ctx.control.check()
                temporary = source.with_name(f".lmt-rename-{uuid.uuid4().hex}{source.suffix}")
                source.rename(temporary)
                staged[source] = temporary
                ctx.progress(index / (2 * len(changed)), f"Staging {source.name}")
            for index, (source, destination) in enumerate(changed.items(), start=1):
                ctx.control.check()
                descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(descriptor)
                reserved.add(destination)
                os.replace(staged[source], destination)
                reserved.remove(destination)
                published[source] = destination
                ctx.progress(0.5 + index / (2 * len(changed)), f"Renamed {destination.name}")
        except Exception as exc:
            rollback_errors: list[str] = []
            for source, destination in reversed(list(published.items())):
                try:
                    destination.rename(staged[source])
                except OSError as rollback_error:
                    rollback_errors.append(f"{destination} -> {staged[source]}: {rollback_error}")
            for source, temporary in staged.items():
                if temporary.exists():
                    try:
                        temporary.rename(source)
                    except OSError as rollback_error:
                        rollback_errors.append(f"{temporary} -> {source}: {rollback_error}")
            for path in reserved:
                try:
                    path.unlink(missing_ok=True)
                except OSError as rollback_error:
                    rollback_errors.append(f"{path}: {rollback_error}")
            if rollback_errors:
                raise ToolError("Rename failed and automatic rollback was incomplete", detail="\n".join(rollback_errors)) from exc
            if isinstance(exc, (ToolError, Cancelled)):
                raise
            if isinstance(exc, OSError):
                raise ToolError(f"Could not rename files: {exc.strerror or exc}") from exc
            raise

        outputs = [changed.get(source, source) for source in sources]
        ctx.log(f"Renamed {len(changed)} file(s)")
        return ItemResult(outputs=outputs, message=f"{len(changed)} file(s) renamed", meta={"renamed": len(changed)})
