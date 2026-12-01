"""Archive creation and safe extraction utilities."""

from __future__ import annotations

import bz2
import errno
import gzip
import lzma
import os
import shutil
import stat
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from app.core.config_schema import Kind, Setting
from app.core.errors import Cancelled, ToolError
from app.core.fsutil import part_file as target_path_part
from app.core.naming import OutputPlanner, guard_output_sources
from app.engines.process import path_arg, run_process
from app.tools.base import (
    BatchTool,
    Category,
    InputMode,
    ItemResult,
    RunContext,
    WorkItem,
    output_settings,
    register_tool,
)

_CHUNK_SIZE = 1024 * 1024
_MAX_COMPONENT_BYTES = 255
_ARCHIVE_EXTENSIONS = frozenset({"zip", "tar", "tgz", "tar.gz", "tar.bz2", "tbz", "tbz2", "tar.xz", "txz", "gz", "bz2", "xz", "7z", "rar"})
_FORMAT_EXTENSIONS = {
    "zip": "zip",
    "tar": "tar",
    "tar.gz": "tar.gz",
    "tar.bz2": "tar.bz2",
    "tar.xz": "tar.xz",
    "7z": "7z",
}


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    """A validated member path and its declared size."""

    path: PurePosixPath
    size: int
    is_dir: bool = False


def _safe_member_path(raw_name: str, max_path_length: int) -> PurePosixPath:
    """Normalize an archive member to a relative POSIX path or reject it."""
    normalized = raw_name.replace("\\", "/")
    if not normalized or "\x00" in normalized or normalized.startswith("/"):
        raise ToolError(f"Unsafe archive path: {raw_name!r}", hint="The archive contains an absolute or invalid path.")
    parts = tuple(part for part in normalized.split("/") if part not in {"", "."})
    if not parts or any(part == ".." for part in parts) or ":" in parts[0]:
        raise ToolError(f"Unsafe archive path: {raw_name!r}", hint="The archive contains a path that could escape its output folder.")
    if len(normalized.encode("utf-8", "surrogatepass")) > max_path_length:
        raise ToolError(f"Archive path is too long: {raw_name!r}", hint="Increase the archive path limit only if you trust this archive.")
    if any(len(part.encode("utf-8", "surrogatepass")) > _MAX_COMPONENT_BYTES for part in parts):
        raise ToolError(f"Archive path contains a name that is too long: {raw_name!r}")
    return PurePosixPath(*parts)


def _validate_members(
    members: list[ArchiveMember],
    *,
    max_entries: int,
    max_bytes: int,
) -> tuple[list[ArchiveMember], int]:
    if len(members) > max_entries:
        raise ToolError(f"Archive contains more than {max_entries:,} entries", hint="Increase the entry limit only for a trusted archive.")
    seen: dict[PurePosixPath, ArchiveMember] = {}
    total_bytes = 0
    for member in members:
        if member.size < 0:
            raise ToolError(f"Archive member has an invalid size: {member.path}")
        if member.path in seen:
            raise ToolError(f"Archive contains a duplicate path: {member.path}")
        seen[member.path] = member
        if not member.is_dir:
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ToolError("Archive exceeds the configured uncompressed size limit", hint="Increase the limit only for an archive you trust.")
    descendants = {
        parent
        for member in members
        for parent in member.path.parents
        if parent != PurePosixPath(".")
    }
    for path, member in seen.items():
        for parent in path.parents:
            parent_member = seen.get(parent)
            if parent_member is not None and not parent_member.is_dir:
                raise ToolError(f"Archive path conflicts with a file: {parent}")
        if not member.is_dir and path in descendants:
            raise ToolError(f"Archive file conflicts with a directory path: {path}")
    return members, total_bytes


def _scan_zip(source: Path, max_path_length: int, max_entries: int, max_bytes: int) -> tuple[list[ArchiveMember], int]:
    try:
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
    except (OSError, zipfile.BadZipFile) as exc:
        raise ToolError(f"Cannot read ZIP archive {source.name}: {exc}") from exc
    if len(infos) > max_entries:
        raise ToolError(f"Archive contains more than {max_entries:,} entries", hint="Increase the entry limit only for a trusted archive.")
    members: list[ArchiveMember] = []
    for info in infos:
        if info.flag_bits & 0x1:
            raise ToolError(f"Encrypted ZIP entries are not supported: {info.filename}")
        mode = (info.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if stat.S_ISLNK(mode) or file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ToolError(f"ZIP contains an unsupported link or special file: {info.filename}")
        is_dir = info.is_dir()
        member_path = _safe_member_path(info.filename, max_path_length)
        members.append(ArchiveMember(member_path, 0 if is_dir else info.file_size, is_dir))
    return _validate_members(members, max_entries=max_entries, max_bytes=max_bytes)


def _scan_tar(source: Path, max_path_length: int, max_entries: int, max_bytes: int) -> tuple[list[ArchiveMember], int]:
    members: list[ArchiveMember] = []
    try:
        with tarfile.open(source, mode="r:*") as archive:
            for entry in archive:
                if len(members) >= max_entries:
                    raise ToolError(f"Archive contains more than {max_entries:,} entries", hint="Increase the entry limit only for a trusted archive.")
                if not entry.isdir() and not entry.isfile():
                    raise ToolError(f"Archive contains a link or unsupported special file: {entry.name}")
                member_path = _safe_member_path(entry.name, max_path_length)
                members.append(ArchiveMember(member_path, 0 if entry.isdir() else entry.size, entry.isdir()))
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise ToolError(f"Cannot read TAR archive {source.name}: {exc}") from exc
    return _validate_members(members, max_entries=max_entries, max_bytes=max_bytes)


def _parse_7z_listing(text: str, max_path_length: int, max_entries: int, max_bytes: int) -> tuple[list[ArchiveMember], int]:
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    listing_started = False
    for line in text.splitlines():
        marker = line.strip()
        if marker in {"--", "----------"}:
            if current:
                records.append(current)
            current = {}
            listing_started = True
            continue
        if not listing_started:
            continue
        if not marker:
            if current:
                records.append(current)
                current = {}
            continue
        key, separator, value = line.partition(" = ")
        if separator:
            current[key] = value
    if current:
        records.append(current)

    members: list[ArchiveMember] = []
    for record in records:
        raw_name = record.get("Path", "")
        if not raw_name or "Type" in record:
            continue
        if any(key in record for key in ("Symbolic Link", "Hard Link", "Link", "Reparse")):
            raise ToolError(f"7-Zip archive contains a link: {raw_name}")
        attributes = record.get("Attributes", "")
        if "lrwx" in attributes.lower():
            raise ToolError(f"7-Zip archive contains a symbolic link: {raw_name}")
        is_dir = record.get("Folder", "").strip() == "+" or attributes.startswith("D")
        try:
            size = 0 if is_dir else int(record.get("Size", "0"))
        except ValueError as exc:
            raise ToolError(f"7-Zip reported an invalid size for {raw_name}") from exc
        members.append(ArchiveMember(_safe_member_path(raw_name, max_path_length), size, is_dir))
        if len(members) > max_entries:
            raise ToolError(f"Archive contains more than {max_entries:,} entries", hint="Increase the entry limit only for a trusted archive.")
    return _validate_members(members, max_entries=max_entries, max_bytes=max_bytes)


def _extract_dir(root: Path, relative: PurePosixPath) -> Path:
    target = root
    for part in relative.parts:
        target = target / part
        if target.is_symlink():
            raise ToolError(f"Refusing to follow an existing symbolic link: {target}")
        if target.exists() and not target.is_dir():
            raise ToolError(f"Archive path conflicts with an existing file: {target}")
        target.mkdir(exist_ok=True)
    return target


def _copy_to_stage(
    source: BinaryIO,
    target: Path,
    member: ArchiveMember,
    *,
    copied_bytes: int,
    total_bytes: int,
    ctx: RunContext,
) -> int:
    written = 0
    with target.open("xb") as output:
        while chunk := source.read(_CHUNK_SIZE):
            ctx.control.check()
            written += len(chunk)
            if written > member.size:
                raise ToolError(f"Archive member is larger than declared: {member.path}")
            output.write(chunk)
            copied_bytes += len(chunk)
            fraction = copied_bytes / total_bytes if total_bytes else 0.0
            ctx.progress(fraction, f"Extracting {member.path.name}")
    if written != member.size:
        raise ToolError(f"Archive member is truncated: {member.path}")
    return copied_bytes


def _ensure_output_parent(root: Path, relative: PurePosixPath, created_dirs: list[Path]) -> Path:
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise ToolError(f"Refusing to follow an existing symbolic link: {current}")
        if current.exists() and not current.is_dir():
            raise ToolError(f"Archive path conflicts with an existing file: {current}")
        if not current.exists():
            current.mkdir()
            created_dirs.append(current)
    return current / relative.name


def _commit_staged(
    staging: Path,
    output: Path,
    members: list[ArchiveMember],
    overwrite: str,
    ctx: RunContext,
) -> int:
    """Install a complete staged archive, restoring existing outputs if the commit fails."""
    if output.is_symlink() or not output.is_dir():
        raise ToolError(f"Archive output is not a safe folder: {output}")
    directories = {member.path for member in members if member.is_dir}
    for member in members:
        directories.update(parent for parent in member.path.parents if parent != PurePosixPath("."))
    files = [member for member in members if not member.is_dir]
    for relative in directories:
        destination = output.joinpath(*relative.parts)
        if destination.is_symlink():
            raise ToolError(f"Refusing to follow an existing symbolic link: {destination}")
        if destination.exists() and not destination.is_dir():
            raise ToolError(f"Archive path conflicts with an existing file: {destination}")
    for member in files:
        destination = output.joinpath(*member.path.parts)
        if destination.is_symlink():
            raise ToolError(f"Refusing to replace an existing symbolic link: {destination}")
        if destination.exists() and not destination.is_file():
            raise ToolError(f"Archive path conflicts with an existing folder: {destination}")
        if destination.exists() and overwrite not in {"overwrite", "skip"}:
            raise ToolError(f"Output already exists: {destination}", hint="Choose an overwrite policy or a different output folder.")

    created_dirs: list[Path] = []
    committed: list[Path] = []
    backups: list[tuple[Path, Path]] = []
    backup_root = Path(tempfile.mkdtemp(prefix=".lmt-archive-backup-", dir=output.parent))
    skipped = 0
    rollback_failed = False
    try:
        for relative in sorted(directories, key=lambda value: (len(value.parts), value.as_posix())):
            ctx.control.check()
            target = output.joinpath(*relative.parts)
            if target.is_symlink():
                raise ToolError(f"Refusing to follow an existing symbolic link: {target}")
            if not target.exists():
                target.mkdir()
                created_dirs.append(target)
        for number, member in enumerate(files, start=1):
            ctx.control.check()
            destination = _ensure_output_parent(output, member.path, created_dirs)
            if destination.exists():
                if overwrite == "skip":
                    skipped += 1
                    continue
                backup = backup_root.joinpath(*member.path.parts)
                backup.parent.mkdir(parents=True, exist_ok=True)
                os.replace(destination, backup)
                backups.append((backup, destination))
            os.replace(staging.joinpath(*member.path.parts), destination)
            committed.append(destination)
            ctx.progress(number / max(1, len(files)), f"Writing {member.path.name}")
    except BaseException as original:
        rollback_errors: list[str] = []
        backed_destinations = {destination for _backup, destination in backups}
        for destination in reversed(committed):
            if destination not in backed_destinations:
                try:
                    destination.unlink()
                except OSError as exc:
                    rollback_errors.append(f"Could not remove {destination}: {exc}")
        for backup, destination in reversed(backups):
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(backup, destination)
            except OSError as exc:
                rollback_errors.append(f"Could not restore {destination}: {exc}")
        for directory in reversed(created_dirs):
            try:
                directory.rmdir()
            except OSError as exc:
                if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                    rollback_errors.append(f"Could not remove {directory}: {exc}")
        if rollback_errors:
            rollback_failed = True
            raise ToolError(
                "Archive extraction failed and some outputs could not be rolled back.",
                detail="\n".join([*rollback_errors, f"Existing-file backups were preserved at {backup_root}"]),
                hint="Restore the listed files manually before removing the backup folder.",
            ) from original
        raise
    finally:
        if not rollback_failed:
            shutil.rmtree(backup_root, ignore_errors=True)
    return skipped


def _compression_stream(kind: str, source: Path) -> BinaryIO:
    if kind == "gz":
        return gzip.open(source, "rb")
    if kind == "bz2":
        return bz2.open(source, "rb")
    return lzma.open(source, "rb")


def _expanded_name(source: Path) -> str:
    if source.suffix.lower() in {".gz", ".bz2", ".xz"}:
        return source.name[: -len(source.suffix)]
    return source.stem


def _sources_and_names(item: WorkItem, include_paths: bool) -> tuple[list[Path], list[str], Path]:
    sources = list(item.sources)
    if not sources:
        raise ToolError("Choose one or more files to archive.")
    resolved: list[Path] = []
    for source in sources:
        if source.is_symlink():
            raise ToolError(f"Cannot archive a symbolic link: {source}")
        try:
            actual = source.resolve(strict=True)
        except OSError as exc:
            raise ToolError(f"Cannot read {source}: {exc}") from exc
        if not actual.is_file():
            raise ToolError(f"Only regular files can be archived: {source}")
        resolved.append(actual)

    base: Path | None = None
    if include_paths and item.base_dir is not None:
        try:
            candidate = item.base_dir.resolve(strict=True)
            if all(source.is_relative_to(candidate) for source in resolved):
                base = candidate
        except OSError:
            pass
    if base is None:
        base = Path(os.path.commonpath([str(source.parent) for source in resolved]))
    names = [
        source.relative_to(base).as_posix() if include_paths else source.name
        for source in resolved
    ]
    for name in names:
        _safe_member_path(name, 32_768)
    if len(set(names)) != len(names):
        raise ToolError("The selected files would have duplicate names in the archive", hint="Enable relative paths or select files with unique names.")
    return resolved, names, base


def _progress_reader(source: BinaryIO, ctx: RunContext, total: int, copied: list[int], label: str) -> BinaryIO:
    """Wrap archive inputs so tarfile can report progress and check for cancellation while copying."""
    class Reader:
        def read(self, size: int = -1) -> bytes:
            ctx.control.check()
            chunk = source.read(size)
            copied[0] += len(chunk)
            ctx.progress(copied[0] / total if total else 1.0, f"Archiving {label}")
            return chunk

        def __getattr__(self, name: str) -> object:
            return getattr(source, name)

    return Reader()  # type: ignore[return-value]


def _add_zip(archive: zipfile.ZipFile, sources: list[Path], names: list[str], ctx: RunContext) -> None:
    total = sum(source.stat().st_size for source in sources)
    copied = [0]
    for source, name in zip(sources, names, strict=True):
        info = zipfile.ZipInfo(name)
        info.compress_type = zipfile.ZIP_DEFLATED
        with source.open("rb") as incoming, archive.open(info, mode="w", force_zip64=True) as outgoing:
            while chunk := incoming.read(_CHUNK_SIZE):
                ctx.control.check()
                outgoing.write(chunk)
                copied[0] += len(chunk)
                ctx.progress(copied[0] / total if total else 1.0, f"Archiving {source.name}")


def _add_tar(archive: tarfile.TarFile, sources: list[Path], names: list[str], ctx: RunContext) -> None:
    total = sum(source.stat().st_size for source in sources)
    copied = [0]
    for source, name in zip(sources, names, strict=True):
        ctx.control.check()
        info = tarfile.TarInfo(name)
        info.size = source.stat().st_size
        info.mode = 0o644
        info.mtime = int(source.stat().st_mtime)
        with source.open("rb") as incoming:
            archive.addfile(info, _progress_reader(incoming, ctx, total, copied, source.name))


@register_tool
class ArchiveExtractor(BatchTool):
    id = "file.archive_extract"
    name = "Archive Extractor"
    description = "Extract ZIP, TAR, gzip, bzip2, xz, and optional 7-Zip archives safely."
    category = Category.FILE
    config_domain = "file"
    config_section = "archive_extract"
    config_title = "Archive extraction"
    icon = "archive"
    order = 10
    input_extensions = _ARCHIVE_EXTENSIONS
    options = (
        Setting("max_unpacked_mb", Kind.INT, 2048, "Maximum uncompressed size (MB)", minimum=1, maximum=32768, advanced=True),
        Setting("max_entries", Kind.INT, 20_000, "Maximum archive entries", minimum=1, maximum=200_000, advanced=True),
        Setting("max_path_length", Kind.INT, 4096, "Maximum path length (bytes)", minimum=128, maximum=32_768, advanced=True),
        *output_settings(),
    )

    def run_item(self, item: WorkItem, options: dict, ctx: RunContext) -> ItemResult:
        if item.source is None:
            raise ToolError("Choose an archive file to extract.")
        source = item.source
        max_bytes = options["max_unpacked_mb"] * 1024 * 1024
        max_entries = options["max_entries"]
        max_path_length = options["max_path_length"]
        suffix = source.suffix.lower().lstrip(".")

        if zipfile.is_zipfile(source):
            members, total = _scan_zip(source, max_path_length, max_entries, max_bytes)
            kind = "zip"
        elif tarfile.is_tarfile(source):
            members, total = _scan_tar(source, max_path_length, max_entries, max_bytes)
            kind = "tar"
        elif suffix in {"gz", "bz2", "xz"}:
            members, total = [], 0
            kind = suffix
        elif suffix in {"7z", "rar"}:
            executable = ctx.services.deps.path("sevenzip")
            if not executable:
                raise ToolError(
                    f"7-Zip is required to extract {source.suffix.upper()} files.",
                    hint="Install 7-Zip or choose a built-in ZIP/TAR archive.",
                )
            listed = run_process(
                [executable, "l", "-slt", "-ba", "--", path_arg(source)],
                control=ctx.control,
                capture_stdout=True,
                stdout_limit=16 * 1024 * 1024,
                on_stderr_line=ctx.log,
            )
            members, total = _parse_7z_listing(
                listed.stdout.decode("utf-8", "replace"),
                max_path_length,
                max_entries,
                max_bytes,
            )
            kind = "7z"
        else:
            raise ToolError(f"Unsupported or invalid archive: {source.name}", hint="Supported formats: ZIP, TAR, gzip, bzip2, xz, and optional 7-Zip.")

        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.config.get("app", "directories.output", "") or ""),
        )
        target = planner.plan_dir(
            source,
            "{name}_extracted",
            base_dir=item.base_dir,
            index=int(item.extra.get("index", 1)),
        )
        if target.skip:
            return ItemResult(outputs=[target.path], message="Output folder already exists; extraction skipped.", skipped=True)
        try:
            with target:
                stage = Path(tempfile.mkdtemp(prefix="archive-extraction-", dir=ctx.temp_dir()))
                if kind == "zip":
                    copied = 0
                    with zipfile.ZipFile(source) as archive:
                        for info, member in zip(archive.infolist(), members):
                            ctx.control.check()
                            if member.is_dir:
                                _extract_dir(stage, member.path)
                                continue
                            destination = stage.joinpath(*member.path.parts)
                            _extract_dir(stage, PurePosixPath(*member.path.parts[:-1])) if len(member.path.parts) > 1 else None
                            with archive.open(info) as incoming:
                                copied = _copy_to_stage(incoming, destination, member, copied_bytes=copied, total_bytes=total, ctx=ctx)
                elif kind == "tar":
                    copied = 0
                    with tarfile.open(source, mode="r:*") as archive:
                        for entry, member in zip(archive, members, strict=True):
                            ctx.control.check()
                            if member.is_dir:
                                _extract_dir(stage, member.path)
                                continue
                            destination = stage.joinpath(*member.path.parts)
                            _extract_dir(stage, PurePosixPath(*member.path.parts[:-1])) if len(member.path.parts) > 1 else None
                            incoming = archive.extractfile(entry)
                            if incoming is None:
                                raise ToolError(f"Cannot read archive member: {member.path}")
                            with incoming:
                                copied = _copy_to_stage(incoming, destination, member, copied_bytes=copied, total_bytes=total, ctx=ctx)
                elif kind == "7z":
                    assert executable is not None
                    run_process(
                        [executable, "x", "-y", f"-o{path_arg(stage)}", "--", path_arg(source)],
                        control=ctx.control,
                        on_stderr_line=ctx.log,
                    )
                    expected = {member.path for member in members}
                    actual_bytes = 0
                    actual_paths: set[PurePosixPath] = set()
                    for child in stage.rglob("*"):
                        if child.is_symlink():
                            raise ToolError(f"7-Zip created a symbolic link: {child.name}")
                        relative = PurePosixPath(child.relative_to(stage).as_posix())
                        actual_paths.add(relative)
                        if child.is_file():
                            actual_bytes += child.stat().st_size
                            if actual_bytes > max_bytes:
                                raise ToolError("Archive exceeds the configured uncompressed size limit")
                    allowed_paths = set(expected)
                    for path in expected:
                        allowed_paths.update(parent for parent in path.parents if parent != PurePosixPath("."))
                    if not actual_paths <= allowed_paths:
                        raise ToolError("7-Zip extracted paths that were not present in the archive listing")
                    if not expected <= actual_paths:
                        raise ToolError("7-Zip did not extract every archive member listed")
                    if actual_bytes != total:
                        raise ToolError("7-Zip extracted data did not match the archive listing")
                else:
                    member_path = _safe_member_path(_expanded_name(source), max_path_length)
                    members = [ArchiveMember(member_path, 0)]
                    destination = stage.joinpath(*member_path.parts)
                    _extract_dir(stage, PurePosixPath(*member_path.parts[:-1])) if len(member_path.parts) > 1 else None
                    copied = 0
                    with _compression_stream(kind, source) as incoming:
                        with destination.open("xb") as output:
                            while chunk := incoming.read(_CHUNK_SIZE):
                                ctx.control.check()
                                copied += len(chunk)
                                if copied > max_bytes:
                                    raise ToolError("Compressed file exceeds the configured uncompressed size limit")
                                output.write(chunk)
                                ctx.progress(min(0.99, copied / max_bytes), f"Extracting {member_path.name}")
                        members[0] = ArchiveMember(member_path, copied)
                    total = copied

                skipped = _commit_staged(stage, target.path, members, planner.overwrite, ctx)
                ctx.progress(1.0, f"Extracted {source.name}")
            file_count = sum(not member.is_dir for member in members) - skipped
            return ItemResult(
                outputs=[target.path],
                message=f"Extracted {file_count} file(s), {skipped} skipped.",
                meta={"files": file_count, "skipped": skipped, "bytes": total},
            )
        except (Cancelled, ToolError):
            raise
        except (OSError, EOFError, RuntimeError, zipfile.BadZipFile, tarfile.TarError, gzip.BadGzipFile, lzma.LZMAError) as exc:
            raise ToolError(f"Could not extract {source.name}: {exc}", hint="Check that the archive is valid and the output folder is writable.") from exc


@register_tool
class ArchiveCreator(BatchTool):
    id = "file.archive_create"
    name = "Archive Creator"
    description = "Create ZIP, TAR, compressed TAR, or optional 7-Zip archives from selected files."
    category = Category.FILE
    config_domain = "file"
    config_section = "archive_create"
    config_title = "Archive creation"
    icon = "archive"
    order = 20
    input_mode = InputMode.MERGE
    input_extensions = frozenset()
    options = (
        Setting("format", Kind.CHOICE, "zip", "Archive format", choices=tuple(_FORMAT_EXTENSIONS)),
        Setting("compression_level", Kind.INT, 6, "Compression level", minimum=0, maximum=9),
        Setting("include_paths", Kind.BOOL, False, "Include relative folder paths"),
        *output_settings(),
    )

    def run_item(self, item: WorkItem, options: dict, ctx: RunContext) -> ItemResult:
        sources, names, base = _sources_and_names(item, options["include_paths"])
        archive_format = options["format"]
        extension = _FORMAT_EXTENSIONS[archive_format]
        level = options["compression_level"]
        planner = OutputPlanner.from_options(
            options,
            fallback_directory=str(ctx.config.get("app", "directories.output", "") or ""),
        )
        target = planner.plan(
            item.source,
            extension,
            base_dir=item.base_dir,
            index=int(item.extra.get("index", 1)),
        )
        if target.skip:
            guard_output_sources(target, sources)
            return ItemResult(outputs=[target.path], message="Archive already exists; creation skipped.", skipped=True)
        try:
            with target, target_path_part(target.path) as temporary:
                guard_output_sources(target, sources)
                if archive_format == "zip":
                    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=level, allowZip64=True) as archive:
                        _add_zip(archive, sources, names, ctx)
                elif archive_format in {"tar", "tar.gz", "tar.bz2", "tar.xz"}:
                    mode = {"tar": "w", "tar.gz": "w:gz", "tar.bz2": "w:bz2", "tar.xz": "w:xz"}[archive_format]
                    kwargs: dict[str, int] = {}
                    if archive_format == "tar.gz":
                        kwargs["compresslevel"] = level
                    elif archive_format == "tar.bz2":
                        kwargs["compresslevel"] = max(1, level)
                    elif archive_format == "tar.xz":
                        kwargs["preset"] = level
                    with tarfile.open(temporary, mode=mode, **kwargs) as archive:
                        _add_tar(archive, sources, names, ctx)
                else:
                    executable = ctx.services.deps.path("sevenzip")
                    if not executable:
                        raise ToolError("7-Zip is required for 7z archive creation.", hint="Install 7-Zip or choose ZIP/TAR.")
                    if not options["include_paths"] and len({source.parent for source in sources}) > 1:
                        raise ToolError("7-Zip cannot flatten files from different folders safely.", hint="Enable relative paths or choose ZIP/TAR.")
                    temporary.unlink(missing_ok=True)
                    args = [
                        executable,
                        "a",
                        "-t7z",
                        f"-mx={level}",
                        "-y",
                        "--",
                        path_arg(temporary),
                        *[f"./{name}" for name in names],
                    ]
                    run_process(args, control=ctx.control, cwd=base, on_stderr_line=ctx.log)
            ctx.progress(1.0, f"Created {target.path.name}")
            return ItemResult(outputs=[target.path], message=f"Created {target.path.name}", meta={"files": len(sources), "format": archive_format})
        except (Cancelled, ToolError):
            raise
        except (OSError, RuntimeError, zipfile.BadZipFile, tarfile.TarError, lzma.LZMAError) as exc:
            raise ToolError(f"Could not create {archive_format} archive: {exc}", hint="Check the input files and output folder.") from exc
__all__ = ["ArchiveCreator", "ArchiveExtractor"]
