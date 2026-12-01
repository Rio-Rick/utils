"""Text-oriented generators, encoders and formatters."""

from __future__ import annotations

import base64
import colorsys
import json
import math
import re
import secrets
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from PIL import ImageColor

from app.core.config_schema import Kind, Setting
from app.core.errors import ToolError
from app.core.fsutil import part_file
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

MAX_TEXT_CHARS = 2_000_000
TEXT_INPUT = Setting("text", Kind.TEXT, "", "Text", "Text to transform.", group="Input")
_OUTPUT = output_settings()


class GeneratedTextTool(BatchTool):
    """Shared safe output handling for utilities that start from form input."""

    category = Category.OTHER
    input_mode = InputMode.NONE
    extension = "txt"
    output_name = "output"
    private_output = False
    requires = ()
    file_hint = "This utility uses the settings below; no input file is required."

    def transform(self, options: Mapping[str, Any]) -> str:
        raise NotImplementedError

    def result_message(self, _payload: str) -> str:
        return "Text file created"

    def run_item(self, item: WorkItem, options: Mapping[str, Any], ctx: RunContext) -> ItemResult:
        del item
        ctx.control.check()
        payload = self.transform(options)
        if len(payload) > MAX_TEXT_CHARS:
            raise ToolError(
                f"Output exceeds the {MAX_TEXT_CHARS:,}-character safety limit",
                hint="Use a smaller input or split the content into separate jobs.",
            )
        target = standalone_output_target(options, ctx.services, self.extension, name=self.output_name)
        with target:
            if target.skip:
                return ItemResult(outputs=[target.path], skipped=True, message="Skipped: output already exists")
            ctx.progress(0.1, "Writing")
            with part_file(target.path) as temporary:
                if self.private_output:
                    temporary.chmod(0o600)
                temporary.write_text(payload, encoding="utf-8")
            ctx.progress(1.0, "Finished")
        ctx.log(f"Created {target.path.name}")
        return ItemResult(
            outputs=[target.path],
            message=self.result_message(payload),
            meta={"characters": len(payload)},
        )


@register_tool
class JsonFormatter(GeneratedTextTool):
    """Format or minify a JSON document."""

    id = "other.json_formatter"
    name = "JSON Formatter"
    description = "Format or minify JSON text and save the result."
    icon = "code"
    keywords = ("json", "format", "minify", "pretty", "validate")
    config_domain = "utilities"
    config_section = "json_formatter"
    config_title = "Text utilities"
    options = (
        Setting("mode", Kind.CHOICE, "format", "Action", choices=("format", "minify"), group="Output"),
        TEXT_INPUT,
        Setting("indent", Kind.INT, 2, "Indentation", "Spaces per nesting level.", minimum=0, maximum=8, group="Output", visible_if={"mode": ("format",)}),
        Setting("sort_keys", Kind.BOOL, False, "Sort object keys", "Sort keys alphabetically.", group="Output"),
        Setting("ensure_ascii", Kind.BOOL, False, "Escape non-ASCII characters", "Write non-ASCII text as \\u escapes.", group="Output"),
        *_OUTPUT,
    )
    output_name = "formatted_json"
    extension = "json"

    def transform(self, options: Mapping[str, Any]) -> str:
        source = options["text"]
        if len(source) > MAX_TEXT_CHARS:
            raise ToolError("JSON input is too large", hint=f"Maximum input size is {MAX_TEXT_CHARS:,} characters.")
        try:
            value = json.loads(source)
        except json.JSONDecodeError as exc:
            raise ToolError(
                f"Invalid JSON at line {exc.lineno}, column {exc.colno}",
                detail=exc.msg,
                hint="Correct the JSON syntax and try again.",
            ) from exc
        indent = int(options["indent"]) if options["mode"] == "format" else None
        return json.dumps(
            value,
            indent=indent,
            separators=(",", ":") if indent is None else None,
            sort_keys=bool(options["sort_keys"]),
            ensure_ascii=bool(options["ensure_ascii"]),
        ) + "\n"


@register_tool
class XmlFormatter(GeneratedTextTool):
    """Parse and pretty-print XML without fetching external resources."""

    id = "other.xml_formatter"
    name = "XML Formatter"
    description = "Validate and pretty-print XML text."
    icon = "code"
    keywords = ("xml", "format", "pretty", "validate")
    config_domain = "utilities"
    config_section = "xml_formatter"
    config_title = "Text utilities"
    options = (
        TEXT_INPUT,
        Setting("indent", Kind.INT, 2, "Indentation", "Spaces per nesting level.", minimum=0, maximum=8, group="Output"),
        *_OUTPUT,
    )
    output_name = "formatted_xml"
    extension = "xml"

    def transform(self, options: Mapping[str, Any]) -> str:
        source = options["text"]
        if len(source) > MAX_TEXT_CHARS:
            raise ToolError("XML input is too large", hint=f"Maximum input size is {MAX_TEXT_CHARS:,} characters.")
        try:
            root = ET.fromstring(source)
        except ET.ParseError as exc:
            line, column = exc.position
            raise ToolError(
                f"Invalid XML at line {line}, column {column}",
                detail=str(exc),
                hint="Correct the XML syntax and try again.",
            ) from exc
        ET.indent(root, space=" " * int(options["indent"]))
        return ET.tostring(root, encoding="unicode", short_empty_elements=True) + "\n"


@register_tool
class UrlCodec(GeneratedTextTool):
    """Percent-encode or decode a URL component."""

    id = "other.url_codec"
    name = "URL Encoder / Decoder"
    description = "Encode or decode URL text, with optional form-style plus signs for spaces."
    icon = "link"
    keywords = ("url", "uri", "percent", "encode", "decode")
    config_domain = "utilities"
    config_section = "url_codec"
    config_title = "Text utilities"
    options = (
        Setting("mode", Kind.CHOICE, "encode", "Action", choices=("encode", "decode"), group="Output"),
        TEXT_INPUT,
        Setting("plus_for_spaces", Kind.BOOL, False, "Use + for spaces", "Use form-style encoding where spaces become +.", group="Output"),
        *_OUTPUT,
    )
    output_name = "url_result"

    def transform(self, options: Mapping[str, Any]) -> str:
        text = options["text"]
        if len(text) > MAX_TEXT_CHARS:
            raise ToolError("URL text is too large")
        if options["mode"] == "encode":
            encode = urllib.parse.quote_plus if options["plus_for_spaces"] else urllib.parse.quote
            return encode(text, safe="") + "\n"
        if re.search(r"%(?![0-9a-fA-F]{2})", text):
            raise ToolError("Invalid percent escape in URL text", hint="Each '%' must be followed by two hexadecimal digits.")
        decode = urllib.parse.unquote_plus if options["plus_for_spaces"] else urllib.parse.unquote
        try:
            return decode(text, errors="strict") + "\n"
        except UnicodeDecodeError as exc:
            raise ToolError("URL text does not decode as UTF-8") from exc


@register_tool
class Base64TextCodec(GeneratedTextTool):
    """Encode UTF-8 text or decode a Base64 string."""

    id = "other.base64_text"
    name = "Base64 Encoder / Decoder"
    description = "Encode UTF-8 text as Base64 or decode a Base64 string back to text."
    icon = "code"
    keywords = ("base64", "encode", "decode", "text")
    config_domain = "utilities"
    config_section = "base64_text"
    config_title = "Text utilities"
    options = (
        Setting("mode", Kind.CHOICE, "encode", "Action", choices=("encode", "decode"), group="Output"),
        TEXT_INPUT,
        Setting("urlsafe", Kind.BOOL, False, "URL-safe alphabet", "Use '-' and '_' instead of '+' and '/'.", group="Output"),
        *_OUTPUT,
    )
    output_name = "base64_result"

    def transform(self, options: Mapping[str, Any]) -> str:
        text = options["text"]
        if len(text) > MAX_TEXT_CHARS:
            raise ToolError("Base64 input is too large")
        if options["mode"] == "encode":
            raw = text.encode("utf-8")
            encoded = base64.urlsafe_b64encode(raw) if options["urlsafe"] else base64.b64encode(raw)
            return encoded.decode("ascii") + "\n"
        compact = "".join(text.split())
        if len(compact) > MAX_TEXT_CHARS:
            raise ToolError("Base64 input is too large")
        compact += "=" * (-len(compact) % 4)
        try:
            raw = base64.b64decode(compact, altchars=b"-_" if options["urlsafe"] else None, validate=True)
            return raw.decode("utf-8", errors="strict") + "\n"
        except (ValueError, UnicodeDecodeError) as exc:
            raise ToolError("Invalid Base64 text", hint="Check the alphabet, padding and UTF-8 content.") from exc


@register_tool
class TimestampConverter(GeneratedTextTool):
    """Convert between Unix seconds and ISO-8601 UTC timestamps."""

    id = "other.timestamp_converter"
    name = "Unix Timestamp Converter"
    description = "Convert Unix seconds to an ISO-8601 UTC timestamp and back."
    icon = "clock"
    keywords = ("timestamp", "unix", "epoch", "date", "time", "utc")
    config_domain = "utilities"
    config_section = "timestamp_converter"
    config_title = "Text utilities"
    options = (
        Setting("mode", Kind.CHOICE, "unix_to_datetime", "Action", choices=("unix_to_datetime", "datetime_to_unix"), choice_labels={"unix_to_datetime": "Unix seconds to date", "datetime_to_unix": "Date to Unix seconds"}, group="Conversion"),
        Setting("value", Kind.STR, "0", "Value", "Unix seconds or an ISO-8601 date such as 2025-01-01T12:00:00Z.", group="Conversion"),
        *_OUTPUT,
    )
    output_name = "timestamp"

    def transform(self, options: Mapping[str, Any]) -> str:
        value = str(options["value"]).strip()
        if not value:
            raise ToolError("Enter a timestamp or date")
        try:
            if options["mode"] == "unix_to_datetime":
                stamp = float(value)
                if not math.isfinite(stamp):
                    raise ValueError("not finite")
                parsed = datetime.fromtimestamp(stamp, tz=timezone.utc)
                result = parsed.strftime("%Y-%m-%dT%H:%M:%S")
                if parsed.microsecond:
                    result += "." + f"{parsed.microsecond:06d}".rstrip("0")
                return result + "Z\n"
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return f"{parsed.timestamp():.6f}".rstrip("0").rstrip(".") + "\n"
        except (OverflowError, OSError, ValueError) as exc:
            raise ToolError("Invalid timestamp or ISO-8601 date", hint="Use finite Unix seconds or a valid ISO-8601 date.") from exc


@register_tool
class UuidGenerator(GeneratedTextTool):
    """Generate cryptographically random UUID version 4 values."""

    id = "other.uuid_generator"
    name = "UUID Generator"
    description = "Generate one or more random UUID version 4 values."
    icon = "key"
    keywords = ("uuid", "guid", "random", "identifier")
    config_domain = "utilities"
    config_section = "uuid_generator"
    config_title = "Text utilities"
    options = (
        Setting("count", Kind.INT, 1, "Number of UUIDs", minimum=1, maximum=100, group="Generation"),
        Setting("uppercase", Kind.BOOL, False, "Uppercase", group="Generation"),
        Setting("braces", Kind.BOOL, False, "Wrap in braces", group="Generation"),
        *_OUTPUT,
    )
    output_name = "uuids"

    def transform(self, options: Mapping[str, Any]) -> str:
        values = []
        for _ in range(int(options["count"])):
            value = str(uuid.uuid4())
            if options["uppercase"]:
                value = value.upper()
            if options["braces"]:
                value = "{" + value + "}"
            values.append(value)
        return "\n".join(values) + "\n"

    def result_message(self, _payload: str) -> str:
        return "UUIDs generated"


@register_tool
class ColorConverter(GeneratedTextTool):
    """Convert common colour notation to HEX, RGB and HSL."""

    id = "other.color_converter"
    name = "Color Converter"
    description = "Convert a named, HEX or RGB colour to HEX, RGB and HSL."
    icon = "palette"
    keywords = ("color", "colour", "hex", "rgb", "hsl", "convert")
    config_domain = "utilities"
    config_section = "color_converter"
    config_title = "Text utilities"
    options = (
        Setting("value", Kind.STR, "#6c8cff", "Colour", "Examples: #6c8cff, rgb(108, 140, 255), navy.", group="Input"),
        *_OUTPUT,
    )
    output_name = "color"

    def transform(self, options: Mapping[str, Any]) -> str:
        try:
            red, green, blue, alpha = ImageColor.getcolor(str(options["value"]), "RGBA")
        except (ValueError, TypeError) as exc:
            raise ToolError("Invalid colour", hint="Use a HEX colour, CSS rgb() value or Pillow-supported colour name.") from exc
        hue, lightness, saturation = colorsys.rgb_to_hls(red / 255, green / 255, blue / 255)
        lines = [
            f"HEX: #{red:02x}{green:02x}{blue:02x}",
            f"RGB: rgb({red}, {green}, {blue})",
            f"HSL: hsl({round(hue * 360)}, {round(saturation * 100)}%, {round(lightness * 100)}%)",
        ]
        if alpha != 255:
            lines.append(f"Alpha: {alpha}")
        return "\n".join(lines) + "\n"


_UNIT_GROUPS: dict[str, dict[str, float]] = {
    "length": {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0, "in": 0.0254, "ft": 0.3048, "mi": 1609.344},
    "mass": {"g": 0.001, "kg": 1.0, "oz": 0.028349523125, "lb": 0.45359237},
    "data": {"B": 1.0, "kB": 1000.0, "MB": 1_000_000.0, "GB": 1_000_000_000.0, "KiB": 1024.0, "MiB": 1_048_576.0, "GiB": 1_073_741_824.0},
    "temperature": {},
}
_ALL_UNITS = tuple(unit for group in _UNIT_GROUPS.values() for unit in group) + ("C", "F", "K")


@register_tool
class UnitConverter(GeneratedTextTool):
    """Convert length, mass, data size and temperature units."""

    id = "other.unit_converter"
    name = "Unit Converter"
    description = "Convert length, mass, data size or temperature values."
    icon = "arrows"
    keywords = ("unit", "convert", "length", "mass", "temperature", "bytes")
    config_domain = "utilities"
    config_section = "unit_converter"
    config_title = "Text utilities"
    options = (
        Setting("category", Kind.CHOICE, "length", "Category", choices=("length", "mass", "data", "temperature"), group="Conversion"),
        Setting("value", Kind.FLOAT, 1.0, "Value", minimum=-1e15, maximum=1e15, group="Conversion"),
        Setting("from_unit", Kind.CHOICE, "m", "From", choices=_ALL_UNITS, group="Conversion"),
        Setting("to_unit", Kind.CHOICE, "cm", "To", choices=_ALL_UNITS, group="Conversion"),
        *_OUTPUT,
    )
    output_name = "unit_conversion"

    def check_options(self, options: Mapping[str, Any]) -> None:
        category = str(options["category"])
        allowed = set(_UNIT_GROUPS[category])
        if category == "temperature":
            allowed = {"C", "F", "K"}
        if options["from_unit"] not in allowed or options["to_unit"] not in allowed:
            raise ToolError(f"Choose units that both belong to {category}")

    def transform(self, options: Mapping[str, Any]) -> str:
        value = float(options["value"])
        source, target = str(options["from_unit"]), str(options["to_unit"])
        if options["category"] == "temperature":
            celsius = {"C": lambda x: x, "F": lambda x: (x - 32) * 5 / 9, "K": lambda x: x - 273.15}[source](value)
            result = {"C": lambda x: x, "F": lambda x: x * 9 / 5 + 32, "K": lambda x: x + 273.15}[target](celsius)
        else:
            scales = _UNIT_GROUPS[str(options["category"])]
            result = value * scales[source] / scales[target]
        return f"{value:g} {source} = {result:.12g} {target}\n"


@register_tool
class PasswordGenerator(GeneratedTextTool):
    """Generate passwords using the operating system's cryptographic random source."""

    id = "other.password_generator"
    name = "Random Password Generator"
    description = "Generate random passwords with configurable length and character sets."
    icon = "key"
    keywords = ("password", "random", "secure", "secret")
    config_domain = "utilities"
    config_section = "password_generator"
    config_title = "Text utilities"
    options = (
        Setting("length", Kind.INT, 20, "Length", minimum=8, maximum=256, group="Generation"),
        Setting("count", Kind.INT, 1, "Number of passwords", minimum=1, maximum=50, group="Generation"),
        Setting("lowercase", Kind.BOOL, True, "Lowercase letters", group="Character sets"),
        Setting("uppercase", Kind.BOOL, True, "Uppercase letters", group="Character sets"),
        Setting("digits", Kind.BOOL, True, "Digits", group="Character sets"),
        Setting("symbols", Kind.BOOL, False, "Symbols", group="Character sets"),
        Setting("exclude_ambiguous", Kind.BOOL, True, "Exclude ambiguous characters", group="Character sets"),
        *_OUTPUT,
    )
    output_name = "passwords"
    private_output = True

    def check_options(self, options: Mapping[str, Any]) -> None:
        if not any(options[key] for key in ("lowercase", "uppercase", "digits", "symbols")):
            raise ToolError("Select at least one character set")

    def transform(self, options: Mapping[str, Any]) -> str:
        lowercase = "abcdefghijkmnopqrstuvwxyz"
        uppercase = "ABCDEFGHJKLMNPQRSTUVWXYZ"
        digits = "23456789"
        symbols = "!@#$%^&*()-_=+[]{}:,.?"
        if not options["exclude_ambiguous"]:
            lowercase += "l"
            uppercase += "IO"
            digits += "10"
        groups = [
            group
            for key, group in (
                ("lowercase", lowercase),
                ("uppercase", uppercase),
                ("digits", digits),
                ("symbols", symbols),
            )
            if options[key]
        ]
        length = int(options["length"])
        if len(groups) > length:
            raise ToolError("Password length is too short for the selected character sets")
        pool = "".join(groups)
        rng = secrets.SystemRandom()
        passwords = []
        for _ in range(int(options["count"])):
            value = [rng.choice(group) for group in groups]
            value.extend(rng.choice(pool) for _ in range(length - len(value)))
            rng.shuffle(value)
            passwords.append("".join(value))
        return "\n".join(passwords) + "\n"

    def result_message(self, _payload: str) -> str:
        return "Password file created; store it securely"
