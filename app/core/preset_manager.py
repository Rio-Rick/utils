"""Persistent, validated user presets and shipped tool presets."""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.errors import ToolError
from app.core.fsutil import atomic_write_text
from app.tools.base import Tool

log = logging.getLogger(__name__)

PRESET_FORMAT = "linux-media-toolkit-presets"
PRESET_VERSION = 1
MAX_PRESET_BYTES = 1_000_000
_NAME_RE = re.compile(r"[^\x00-\x1f]{1,80}")


class PresetError(ValueError):
    """A preset cannot be loaded, validated or saved safely."""


@dataclass(frozen=True, slots=True)
class Preset:
    """One named set of validated options for a tool."""

    id: str
    tool_id: str
    name: str
    options: Mapping[str, Any]
    builtin: bool = False
    is_default: bool = False


class PresetManager:
    """Store user presets atomically and expose immutable shipped presets."""

    def __init__(self, path: Path, builtin_path: Path) -> None:
        self.path = Path(path)
        self._builtins, self._builtin_defaults = self._read_builtins(Path(builtin_path))
        self._user: list[Preset] = []
        self._default_ids: dict[str, str] = {}
        self.load_error = ""
        self.reload()

    @staticmethod
    def _read_json(path: Path) -> Any:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PresetError(f"Cannot read preset file {path}: {exc.strerror or exc}") from exc
        if len(data) > MAX_PRESET_BYTES:
            raise PresetError(f"Preset file exceeds the {MAX_PRESET_BYTES:,}-byte limit")
        try:
            return json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PresetError(f"Invalid preset JSON: {exc}") from exc

    @classmethod
    def _read_builtins(cls, path: Path) -> tuple[tuple[Preset, ...], dict[str, str]]:
        raw = cls._read_json(path)
        if not isinstance(raw, list):
            raise PresetError("Built-in presets must be a JSON list")
        presets: list[Preset] = []
        defaults: dict[str, str] = {}
        ids: set[str] = set()
        for value in raw:
            preset = cls._parse_preset(value, builtin=True)
            if preset.id in ids:
                raise PresetError(f"Duplicate built-in preset id: {preset.id}")
            ids.add(preset.id)
            presets.append(preset)
            if value.get("default") is True:
                if preset.tool_id in defaults:
                    raise PresetError(f"More than one built-in default for {preset.tool_id}")
                defaults[preset.tool_id] = preset.id
        return tuple(presets), defaults

    @staticmethod
    def _parse_preset(value: Any, *, builtin: bool = False) -> Preset:
        if not isinstance(value, Mapping):
            raise PresetError("Each preset must be an object")
        preset_id, tool_id, name = value.get("id"), value.get("tool_id"), value.get("name")
        options = value.get("options")
        if not all(isinstance(part, str) and part for part in (preset_id, tool_id, name)):
            raise PresetError("Preset id, tool_id and name must be non-empty text")
        if not _NAME_RE.fullmatch(name.strip()):
            raise PresetError("Preset names must contain 1-80 printable characters")
        if not isinstance(options, Mapping) or not all(isinstance(key, str) for key in options):
            raise PresetError(f"Options for preset {name!r} must be an object")
        try:
            safe_options = json.loads(json.dumps(dict(options), allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise PresetError(f"Options for preset {name!r} are not JSON-safe") from exc
        return Preset(preset_id, tool_id, name.strip(), safe_options, builtin)

    def reload(self) -> None:
        """Reload custom data without modifying a malformed file."""
        self._user = []
        self._default_ids = {}
        self.load_error = ""
        if not self.path.exists():
            return
        try:
            raw = self._read_json(self.path)
            if not isinstance(raw, Mapping) or raw.get("format") != PRESET_FORMAT or raw.get("version") != PRESET_VERSION:
                raise PresetError("Unsupported preset file format or version")
            entries = raw.get("presets", [])
            defaults = raw.get("defaults", {})
            if not isinstance(entries, list) or not isinstance(defaults, Mapping):
                raise PresetError("Preset file must contain a list of presets and a defaults object")
            presets = [self._parse_preset(value) for value in entries]
            if any(preset.builtin for preset in presets):
                raise PresetError("Custom preset data cannot mark a preset as built-in")
            if len({preset.id for preset in presets}) != len(presets):
                raise PresetError("Preset ids must be unique")
            if not all(isinstance(tool, str) and isinstance(preset_id, str) for tool, preset_id in defaults.items()):
                raise PresetError("Preset defaults must map tool ids to preset ids")
            self._user = presets
            self._default_ids = dict(defaults)
        except PresetError as exc:
            self.load_error = str(exc)
            log.error("Could not load user presets from %s: %s", self.path, exc)

    def list(self, tool_id: str | None = None) -> list[Preset]:
        """Return presets, with the user's selected defaults marked."""
        presets = [*self._builtins, *self._user]
        if tool_id:
            presets = [preset for preset in presets if preset.tool_id == tool_id]
        defaults = {**self._builtin_defaults, **self._default_ids}
        return [
            Preset(
                preset.id,
                preset.tool_id,
                preset.name,
                copy.deepcopy(dict(preset.options)),
                preset.builtin,
                defaults.get(preset.tool_id) == preset.id,
            )
            for preset in presets
        ]

    def get(self, preset_id: str) -> Preset | None:
        """Find a preset by id and return a defensive copy."""
        return next((preset for preset in self.list() if preset.id == preset_id), None)

    def default_id(self, tool_id: str) -> str:
        """The selected default id, or the shipped default for ``tool_id``."""
        return self._default_ids.get(tool_id, self._builtin_defaults.get(tool_id, ""))

    @staticmethod
    def _validate(tool: Tool, name: str, options: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name.strip()):
            raise PresetError("Preset names must contain 1-80 printable characters")
        unknown = set(options) - set(tool.option_map())
        if unknown:
            raise PresetError("Unknown option(s): " + ", ".join(sorted(unknown)))
        try:
            cleaned = tool.validate_options(options)
            safe = json.loads(json.dumps(cleaned, allow_nan=False))
        except (ToolError, TypeError, ValueError) as exc:
            raise PresetError(f"Preset options are invalid: {exc}") from exc
        return name.strip(), safe

    def create(self, tool: Tool, name: str, options: Mapping[str, Any]) -> Preset:
        """Create a custom preset after validating it against its tool."""
        self._assert_writable()
        clean_name, clean_options = self._validate(tool, name, options)
        preset = Preset(f"user.{uuid4().hex}", tool.id, clean_name, clean_options)
        self._user.append(preset)
        try:
            self._save()
        except PresetError:
            self._user.pop()
            raise
        return preset

    def update(self, preset_id: str, tool: Tool, name: str, options: Mapping[str, Any]) -> Preset:
        """Update a custom preset; built-in presets are read-only."""
        self._assert_writable()
        index = next((i for i, preset in enumerate(self._user) if preset.id == preset_id), None)
        if index is None:
            raise PresetError("Only custom presets can be edited")
        clean_name, clean_options = self._validate(tool, name, options)
        current = self._user[index]
        updated = Preset(current.id, tool.id, clean_name, clean_options)
        self._user[index] = updated
        try:
            self._save()
        except PresetError:
            self._user[index] = current
            raise
        return updated

    def duplicate(self, preset_id: str, name: str = "") -> Preset:
        """Copy any preset into a new editable user preset."""
        self._assert_writable()
        source = self.get(preset_id)
        if source is None:
            raise PresetError("Preset no longer exists")
        clean_name = name or f"{source.name} copy"
        if not _NAME_RE.fullmatch(clean_name.strip()):
            raise PresetError("Preset names must contain 1-80 printable characters")
        duplicate = Preset(f"user.{uuid4().hex}", source.tool_id, clean_name.strip(), copy.deepcopy(dict(source.options)))
        self._user.append(duplicate)
        try:
            self._save()
        except PresetError:
            self._user.pop()
            raise
        return duplicate

    def delete(self, preset_id: str) -> None:
        """Delete a user preset; selecting it as default is cleared as well."""
        self._assert_writable()
        preset = next((item for item in self._user if item.id == preset_id), None)
        if preset is None:
            raise PresetError("Only custom presets can be deleted")
        index = self._user.index(preset)
        default_id = self._default_ids.get(preset.tool_id)
        self._user.remove(preset)
        if self._default_ids.get(preset.tool_id) == preset.id:
            self._default_ids.pop(preset.tool_id, None)
        try:
            self._save()
        except PresetError:
            self._user.insert(index, preset)
            if default_id is not None:
                self._default_ids[preset.tool_id] = default_id
            raise

    def set_default(self, tool_id: str, preset_id: str) -> None:
        """Select a built-in or custom default preset for one tool."""
        self._assert_writable()
        preset = self.get(preset_id)
        if preset is None or preset.tool_id != tool_id:
            raise PresetError("Choose a preset belonging to this tool")
        previous = self._default_ids.get(tool_id)
        builtin_default = self._builtin_defaults.get(tool_id)
        if preset_id == builtin_default:
            self._default_ids.pop(tool_id, None)
        else:
            self._default_ids[tool_id] = preset_id
        try:
            self._save()
        except PresetError:
            if previous is None:
                self._default_ids.pop(tool_id, None)
            else:
                self._default_ids[tool_id] = previous
            raise

    def import_file(self, path: Path, tools: Mapping[str, Tool]) -> list[Preset]:
        """Import a JSON preset bundle, validating every item before saving any of them."""
        self._assert_writable()
        raw = self._read_json(Path(path))
        if (
            not isinstance(raw, Mapping)
            or raw.get("format") != PRESET_FORMAT
            or raw.get("version") != PRESET_VERSION
            or not isinstance(raw.get("presets"), list)
        ):
            raise PresetError("This is not a supported preset export")
        imported: list[Preset] = []
        for value in raw["presets"]:
            preset = self._parse_preset(value)
            tool = tools.get(preset.tool_id)
            if tool is None:
                raise PresetError(f"Unknown tool in preset file: {preset.tool_id}")
            name, options = self._validate(tool, preset.name, preset.options)
            imported.append(Preset(f"user.{uuid4().hex}", tool.id, name, options))
        existing_count = len(self._user)
        self._user.extend(imported)
        try:
            self._save()
        except PresetError:
            del self._user[existing_count:]
            raise
        return imported

    def export_file(self, preset_id: str, path: Path) -> Path:
        """Export one preset as a portable JSON bundle."""
        preset = self.get(preset_id)
        if preset is None:
            raise PresetError("Preset no longer exists")
        bundle = {
            "format": PRESET_FORMAT,
            "version": PRESET_VERSION,
            "presets": [{
                "id": preset.id,
                "tool_id": preset.tool_id,
                "name": preset.name,
                "options": dict(preset.options),
            }],
        }
        try:
            atomic_write_text(Path(path), json.dumps(bundle, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
        except (OSError, TypeError, ValueError) as exc:
            raise PresetError(f"Could not export preset: {exc}") from exc
        return Path(path)

    def _assert_writable(self) -> None:
        if self.load_error:
            raise PresetError(f"User presets were left unchanged: {self.load_error}")

    def _save(self) -> None:
        payload = {
            "format": PRESET_FORMAT,
            "version": PRESET_VERSION,
            "defaults": self._default_ids,
            "presets": [
                {"id": p.id, "tool_id": p.tool_id, "name": p.name, "options": dict(p.options)}
                for p in self._user
            ],
        }
        try:
            atomic_write_text(
                self.path,
                json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                mode=0o600,
            )
        except (OSError, TypeError, ValueError) as exc:
            raise PresetError(f"Could not save presets: {exc}") from exc
