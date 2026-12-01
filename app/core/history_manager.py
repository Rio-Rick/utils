"""Persistent processing history (SQLite, one row per finished work item).

The history never gets in the way of processing: when the database cannot be opened (read-only
disk, a damaged file that cannot be moved aside) it switches itself off and every call becomes
a no-op. A damaged database is renamed to ``<name>.corrupt-<time>`` and replaced by a fresh one,
so the history of an earlier session is never silently thrown away.

The manager is Qt-free. The job manager calls it from the GUI thread; every operation takes a
lock, so a worker thread may run a search as well.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.jobs import ItemRecord, ItemState, Job
from app.tools.base import WorkItem

if TYPE_CHECKING:
    from app.core.config_manager import ConfigManager

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
BUSY_TIMEOUT = 5.0            # seconds to wait while another process holds the database
PRUNE_EVERY = 50              # apply the size and age limits after this many new entries
MAX_TEXT = 2000              # longer messages are cut
MAX_OPTIONS_JSON = 64 * 1024  # larger option sets are not stored
STATUSES = ("done", "skipped", "failed", "cancelled")
SEARCH_COLUMNS = ("name", "tool_name", "inputs", "outputs", "message", "error", "preset")
_DELETE_CHUNK = 500

_COLUMNS = (
    "batch", "tool_id", "tool_name", "name", "inputs", "outputs", "work", "input_format", "output_format",
    "input_size", "output_size", "duration", "started_at", "finished_at", "status", "message", "error",
    "preset", "options",
)
_INSERT = f"INSERT INTO entries ({', '.join(_COLUMNS)}) VALUES ({', '.join(':' + name for name in _COLUMNS)})"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS entries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch         TEXT    NOT NULL,
    tool_id       TEXT    NOT NULL,
    tool_name     TEXT    NOT NULL,
    name          TEXT    NOT NULL,
    inputs        TEXT    NOT NULL,
    outputs       TEXT    NOT NULL,
    work          TEXT    NOT NULL,
    input_format  TEXT    NOT NULL DEFAULT '',
    output_format TEXT    NOT NULL DEFAULT '',
    input_size    INTEGER,
    output_size   INTEGER,
    duration      REAL    NOT NULL DEFAULT 0,
    started_at    REAL    NOT NULL,
    finished_at   REAL    NOT NULL,
    status        TEXT    NOT NULL,
    message       TEXT    NOT NULL DEFAULT '',
    error         TEXT    NOT NULL DEFAULT '',
    preset        TEXT    NOT NULL DEFAULT '',
    options       TEXT
);
CREATE INDEX IF NOT EXISTS entries_finished ON entries (finished_at);
CREATE INDEX IF NOT EXISTS entries_tool ON entries (tool_id);
CREATE INDEX IF NOT EXISTS entries_batch ON entries (batch);
PRAGMA user_version = {SCHEMA_VERSION};
"""


@dataclass(frozen=True, slots=True, eq=False)
class HistoryEntry:
    """One processed work item as stored in the history."""

    id: int
    batch: str                  # entries of one job share it (unique across sessions)
    tool_id: str
    tool_name: str
    name: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    input_format: str
    output_format: str
    input_size: int | None
    output_size: int | None
    duration: float             # seconds of processing
    started_at: float           # epoch seconds
    finished_at: float
    status: str                 # one of STATUSES
    message: str
    error: str
    preset: str
    options: dict[str, Any] | None  # None when the options were not stored
    work: dict[str, Any]

    @property
    def ok(self) -> bool:
        return self.status in ("done", "skipped")

    @property
    def primary_output(self) -> Path | None:
        return Path(self.outputs[0]) if self.outputs else None

    @property
    def output_dir(self) -> Path | None:
        """The folder holding the result, for "open output directory"."""
        output = self.primary_output
        if output is None:
            return None
        return output if output.is_dir() else output.parent

    def work_item(self) -> WorkItem:
        """Rebuild the work item, to run the same input again."""
        source, base = self.work.get("source"), self.work.get("base_dir")
        return WorkItem(
            Path(source) if source else None,
            Path(base) if base else None,
            str(self.work.get("label") or ""),
            dict(self.work.get("extra") or {}),
        )


@dataclass(frozen=True, slots=True)
class RecentFile:
    """An output file that still exists, for the dashboard."""

    path: Path
    tool_id: str
    finished_at: float


def _load(text: str | None, kind: type) -> Any:
    """Parse a JSON column; anything unexpected gives an empty ``kind``."""
    if not text:
        return kind()
    try:
        value = json.loads(text)
    except ValueError:
        return kind()
    return value if isinstance(value, kind) else kind()


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _format_label(declared: object, paths: Sequence[str]) -> str:
    """The format a tool reported, else the extension of the first file ("PNG", "MP4")."""
    text = str(declared or "").strip() or (Path(paths[0]).suffix.lstrip(".") if paths else "")
    return text.upper()


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _files_size(paths: Sequence[str]) -> int | None:
    """Total size of the existing files among ``paths`` (``None`` when there are none)."""
    total, found = 0, False
    for path in paths:
        try:
            total += os.stat(path).st_size
            found = True
        except OSError:
            continue
    return total if found else None


def _escape_like(word: str) -> str:
    return word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_corrupt(exc: sqlite3.Error) -> bool:
    return getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


class HistoryManager:
    """Records finished items and answers the questions of the History page and the dashboard."""

    def __init__(self, db_path: Path | str, config: ConfigManager | None = None) -> None:
        self._path = Path(db_path)
        self._config = config
        self._lock = threading.RLock()
        self._subscribers: list[Callable[[], None]] = []
        self._session = secrets.token_hex(4)  # entries of one job share a batch id; sessions must never collide
        self._inserted = 0
        self._warned = False
        self._conn: sqlite3.Connection | None = self._open()
        if self._conn is not None:
            self.prune()

    # ------------------------------------------------------------------ state
    @property
    def path(self) -> Path:
        return self._path

    @property
    def available(self) -> bool:
        """False when the database could not be opened; the history then does nothing."""
        return self._conn is not None

    @property
    def enabled(self) -> bool:
        """True when ``app.history.enabled`` is on."""
        return bool(self._setting("history.enabled", True))

    def _setting(self, key: str, default: Any) -> Any:
        return default if self._config is None else self._config.get("app", key, default)

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Call ``callback`` after every change (new entries, deletions); returns the unsubscribe function."""
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._subscribers.remove(callback)

        return unsubscribe

    def _notify(self) -> None:
        for callback in list(self._subscribers):
            try:
                callback()
            except Exception:
                log.exception("A history subscriber failed")

    # ------------------------------------------------------------------ opening
    def _open(self) -> sqlite3.Connection | None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("The history is unavailable: %s", exc)
            return None
        for attempt in (1, 2):
            try:
                return self._connect()
            except sqlite3.DatabaseError as exc:
                if attempt == 1 and _is_corrupt(exc) and self._quarantine():
                    log.warning("The history database was damaged and has been set aside (%s)", exc)
                    continue
                log.warning("The history is unavailable: %s", exc)
                return None
            except (sqlite3.Error, OSError) as exc:
                log.warning("The history is unavailable: %s", exc)
                return None
        return None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=BUSY_TIMEOUT, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                conn.executescript(_SCHEMA)
            elif version > SCHEMA_VERSION:
                log.warning("The history database was written by a newer version (schema %d)", version)
        except BaseException:
            conn.close()
            raise
        return conn

    def _quarantine(self) -> bool:
        """Move a damaged database (and its journal files) aside so a new one can be created."""
        target = self._path.with_name(f"{self._path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            os.replace(self._path, target)
        except OSError:
            return False
        for suffix in ("-wal", "-shm"):
            with contextlib.suppress(OSError):
                os.replace(f"{self._path}{suffix}", f"{target}{suffix}")
        return True

    def close(self) -> None:
        """Close the database; later calls do nothing."""
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.close()

    # ------------------------------------------------------------------ low level
    def _fail(self, exc: sqlite3.Error) -> None:
        if not self._warned:  # one warning is enough; a full disk would otherwise flood the log
            self._warned = True
            log.warning("The history database reported an error: %s", exc)

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            if self._conn is None:
                return []
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                self._fail(exc)
                return []

    def _write(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run a modifying statement; returns the number of affected rows."""
        with self._lock:
            if self._conn is None:
                return 0
            try:
                count = self._conn.execute(sql, params).rowcount
                self._conn.commit()
            except sqlite3.Error as exc:
                self._rollback_locked()
                self._fail(exc)
                return 0
            return max(0, count)

    def _rollback_locked(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.rollback()

    # ------------------------------------------------------------------ recording
    def record(self, job: Job, item: ItemRecord) -> int | None:
        """Store the final result of ``item``; returns the entry id (``None`` when nothing was stored)."""
        if not self.enabled or not item.state.finished:
            return None
        values = self._values(job, item)
        with self._lock:
            if self._conn is None:
                return None
            try:
                cursor = self._conn.execute(_INSERT, values)
                self._conn.commit()
            except sqlite3.Error as exc:
                self._rollback_locked()
                self._fail(exc)
                return None
            entry_id = cursor.lastrowid
            self._inserted += 1
            if self._inserted % PRUNE_EVERY == 0:
                self._prune_locked()
        self._notify()
        return entry_id

    def _values(self, job: Job, item: ItemRecord) -> dict[str, Any]:
        work = item.work
        meta = item.result.meta if item.result is not None else {}
        inputs = [str(path) for path in work.sources]
        outputs = [str(path) for path in item.outputs]
        finished = item.finished_at or time.time()
        in_size = _as_int(meta.get("input_size"))
        if in_size is None:
            in_size = _files_size(inputs)
        out_size = _as_int(meta.get("output_size"))
        if out_size is None:
            out_size = _files_size(outputs)
        return {
            "batch": f"{self._session}-{job.id}",
            "tool_id": job.tool.id,
            "tool_name": job.tool.name,
            "name": _clip(item.name, 500),
            "inputs": json.dumps(inputs, ensure_ascii=False),
            "outputs": json.dumps(outputs, ensure_ascii=False),
            "work": json.dumps(
                {
                    "source": str(work.source) if work.source else None,
                    "base_dir": str(work.base_dir) if work.base_dir else None,
                    "label": work.label,
                    "extra": dict(work.extra),
                },
                ensure_ascii=False,
                default=str,
            ),
            "input_format": _format_label(meta.get("input_format"), inputs),
            "output_format": _format_label(meta.get("output_format"), outputs),
            "input_size": in_size,
            "output_size": out_size,
            "duration": float(item.duration),
            "started_at": float(item.started_at or finished - item.duration),
            "finished_at": float(finished),
            "status": item.state.value,
            "message": "" if item.state is ItemState.FAILED else _clip(item.message),  # a failure's text lives in `error`
            "error": _clip(item.error.message if item.error is not None else ""),
            "preset": job.preset,
            "options": self._options_json(job),
        }

    def _options_json(self, job: Job) -> str | None:
        """The job's options as JSON, without sensitive values; ``None`` when they should not be kept."""
        if not self._setting("history.store_options", True):
            return None
        hidden = {setting.key for setting in getattr(job.tool, "options", ()) if setting.sensitive}
        values = {key: value for key, value in job.options.items() if key not in hidden}
        try:
            text = json.dumps(values, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return None
        return text if len(text) <= MAX_OPTIONS_JSON else None

    # ------------------------------------------------------------------ reading
    @staticmethod
    def _entry(row: sqlite3.Row) -> HistoryEntry:
        options = row["options"]
        return HistoryEntry(
            id=row["id"],
            batch=row["batch"],
            tool_id=row["tool_id"],
            tool_name=row["tool_name"],
            name=row["name"],
            inputs=tuple(str(p) for p in _load(row["inputs"], list)),
            outputs=tuple(str(p) for p in _load(row["outputs"], list)),
            input_format=row["input_format"],
            output_format=row["output_format"],
            input_size=row["input_size"],
            output_size=row["output_size"],
            duration=row["duration"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            status=row["status"],
            message=row["message"],
            error=row["error"],
            preset=row["preset"],
            options=_load(options, dict) if options else None,
            work=_load(row["work"], dict),
        )

    @staticmethod
    def _filter(text: str, tool_id: str, status: str) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        for word in text.split():  # every word must match somewhere
            pattern = f"%{_escape_like(word)}%"
            clauses.append("(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in SEARCH_COLUMNS) + ")")
            params.extend([pattern] * len(SEARCH_COLUMNS))
        if tool_id:
            clauses.append("tool_id = ?")
            params.append(tool_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def search(
        self, text: str = "", *, tool_id: str = "", status: str = "", limit: int = 200, offset: int = 0
    ) -> list[HistoryEntry]:
        """Entries newest first. ``text`` is matched (case-insensitively) against names, paths, tool, preset and messages."""
        where, params = self._filter(text, tool_id, status)
        rows = self._query(
            f"SELECT * FROM entries{where} ORDER BY finished_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, max(0, limit), max(0, offset)],
        )
        return [self._entry(row) for row in rows]

    def count(self, text: str = "", *, tool_id: str = "", status: str = "") -> int:
        where, params = self._filter(text, tool_id, status)
        rows = self._query(f"SELECT COUNT(*) FROM entries{where}", params)
        return int(rows[0][0]) if rows else 0

    def get(self, entry_id: int) -> HistoryEntry | None:
        rows = self._query("SELECT * FROM entries WHERE id = ?", (entry_id,))
        return self._entry(rows[0]) if rows else None

    def batch(self, batch_id: str) -> list[HistoryEntry]:
        """Every entry of one job, in processing order (to retry a whole job)."""
        rows = self._query("SELECT * FROM entries WHERE batch = ? ORDER BY id", (batch_id,))
        return [self._entry(row) for row in rows]

    def tools(self) -> list[tuple[str, str]]:
        """``(tool id, tool name)`` of every tool in the history, for the filter list."""
        rows = self._query("SELECT tool_id, MAX(tool_name) AS name FROM entries GROUP BY tool_id ORDER BY name COLLATE NOCASE")
        return [(row["tool_id"], row["name"]) for row in rows]

    def recent_tools(self, limit: int = 8) -> list[str]:
        """Ids of the most recently used tools, newest first."""
        rows = self._query(
            "SELECT tool_id, MAX(finished_at) AS last FROM entries GROUP BY tool_id ORDER BY last DESC LIMIT ?",
            (max(0, limit),),
        )
        return [row["tool_id"] for row in rows]

    def recent_files(self, limit: int = 10) -> list[RecentFile]:
        """The newest output files that still exist."""
        if limit <= 0:
            return []
        found: list[RecentFile] = []
        seen: set[str] = set()
        rows = self._query(
            "SELECT tool_id, outputs, finished_at FROM entries WHERE status = 'done' AND outputs != '[]' "
            "ORDER BY finished_at DESC, id DESC LIMIT ?",
            (max(1, limit) * 20,),
        )
        for row in rows:
            for path in _load(row["outputs"], list):
                if not isinstance(path, str) or path in seen:
                    continue
                seen.add(path)
                if os.path.exists(path):
                    found.append(RecentFile(Path(path), row["tool_id"], row["finished_at"]))
                    if len(found) >= limit:
                        return found
        return found

    # ------------------------------------------------------------------ removing
    def delete(self, ids: Iterable[int]) -> int:
        """Delete the given entries; returns how many were removed."""
        wanted = list(ids)
        removed = 0
        for start in range(0, len(wanted), _DELETE_CHUNK):
            chunk = wanted[start : start + _DELETE_CHUNK]
            removed += self._write(f"DELETE FROM entries WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        if removed:
            self._notify()
        return removed

    def clear(self) -> int:
        """Delete the whole history; returns how many entries there were."""
        removed = self._write("DELETE FROM entries")
        if removed:
            with self._lock, contextlib.suppress(sqlite3.Error):
                if self._conn is not None:
                    self._conn.execute("VACUUM")
            self._notify()
        return removed

    def prune(self) -> int:
        """Apply ``app.history.retention_days`` and ``app.history.max_entries``; returns how many entries went."""
        with self._lock:
            removed = self._prune_locked()
        if removed:
            self._notify()
        return removed

    def _prune_locked(self) -> int:
        if self._conn is None:
            return 0
        removed = 0
        try:
            days = int(self._setting("history.retention_days", 0) or 0)
            if days > 0:
                removed += self._conn.execute("DELETE FROM entries WHERE finished_at < ?", (time.time() - days * 86400,)).rowcount
            keep = int(self._setting("history.max_entries", 5000) or 0)
            if keep > 0:  # a negative LIMIT means "no limit" in SQLite: everything after the newest `keep` goes
                removed += self._conn.execute(
                    "DELETE FROM entries WHERE id IN (SELECT id FROM entries ORDER BY finished_at DESC, id DESC LIMIT -1 OFFSET ?)",
                    (keep,),
                ).rowcount
            self._conn.commit()
        except sqlite3.Error as exc:
            self._rollback_locked()
            removed = 0
            self._fail(exc)
        return removed
