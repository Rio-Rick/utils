from __future__ import annotations

from pathlib import Path

import pytest

from app.core.errors import ToolError
from app.tools.base import RunContext, WorkItem


def run_tool(services, tool_id: str, tmp_path: Path, overrides: dict) -> tuple[object, Path]:
    tool = services.plugins.get(tool_id)
    assert tool is not None
    directory = tmp_path / tool_id.replace(".", "-")
    options = tool.resolve_options(
        services,
        overrides={
            **overrides,
            "output.location": "custom",
            "output.directory": str(directory),
        },
    )
    result = tool.run_item(WorkItem(label=tool.name, extra={"index": 1}), options, RunContext(services))
    output = result.primary_output
    assert output is not None and output.is_file()
    return result, output


def test_json_formatter_pretty_prints_and_reports_invalid_json(services, tmp_path: Path) -> None:
    _, output = run_tool(
        services,
        "other.json_formatter",
        tmp_path,
        {"text": '{"z":1,"a":[true]}', "sort_keys": True, "indent": 2},
    )
    assert output.read_text() == '{\n  "a": [\n    true\n  ],\n  "z": 1\n}\n'

    tool = services.plugins.get("other.json_formatter")
    assert tool is not None
    options = tool.resolve_options(services, overrides={"text": "{broken"})
    with pytest.raises(ToolError, match="Invalid JSON"):
        tool.run_item(WorkItem(label=tool.name), options, RunContext(services))


def test_xml_and_url_tools_transform_text_safely(services, tmp_path: Path) -> None:
    _, xml_output = run_tool(
        services,
        "other.xml_formatter",
        tmp_path,
        {"text": "<root><item>value</item></root>", "indent": 2},
    )
    assert xml_output.read_text() == "<root>\n  <item>value</item>\n</root>\n"

    _, url_output = run_tool(
        services,
        "other.url_codec",
        tmp_path,
        {"text": "a b/c", "mode": "encode"},
    )
    assert url_output.read_text() == "a%20b%2Fc\n"


def test_base64_and_timestamp_roundtrip(services, tmp_path: Path) -> None:
    _, encoded = run_tool(
        services,
        "other.base64_text",
        tmp_path,
        {"text": "Linux ✓", "mode": "encode", "urlsafe": True},
    )
    assert encoded.read_text().strip() == "TGludXgg4pyT"
    _, decoded = run_tool(
        services,
        "other.base64_text",
        tmp_path,
        {"text": encoded.read_text(), "mode": "decode", "urlsafe": True},
    )
    assert decoded.read_text() == "Linux ✓\n"

    _, stamp = run_tool(
        services,
        "other.timestamp_converter",
        tmp_path,
        {"value": "0", "mode": "unix_to_datetime"},
    )
    assert stamp.read_text() == "1970-01-01T00:00:00Z\n"
    _, seconds = run_tool(
        services,
        "other.timestamp_converter",
        tmp_path,
        {"value": "1970-01-01T00:00:01Z", "mode": "datetime_to_unix"},
    )
    assert seconds.read_text() == "1\n"


def test_color_and_temperature_conversion(services, tmp_path: Path) -> None:
    _, color = run_tool(services, "other.color_converter", tmp_path, {"value": "rgb(255, 0, 0)"})
    assert color.read_text().splitlines()[:2] == ["HEX: #ff0000", "RGB: rgb(255, 0, 0)"]

    _, temperature = run_tool(
        services,
        "other.unit_converter",
        tmp_path,
        {"category": "temperature", "value": 100, "from_unit": "C", "to_unit": "F"},
    )
    assert temperature.read_text() == "100 C = 212 F\n"

    tool = services.plugins.get("other.unit_converter")
    assert tool is not None
    with pytest.raises(ToolError, match="belong to"):
        tool.validate_options({"category": "length", "from_unit": "C", "to_unit": "m"})
    with pytest.raises(ToolError, match="Invalid settings") as exc:
        tool.validate_options({"value": float("nan")})
    assert "finite" in exc.value.detail


def test_uuid_and_password_generators_create_usable_values(services, tmp_path: Path) -> None:
    _, uuids = run_tool(services, "other.uuid_generator", tmp_path, {"count": 2})
    values = uuids.read_text().splitlines()
    assert len(values) == 2 and values[0] != values[1]
    assert all(len(value) == 36 for value in values)

    _, password_file = run_tool(
        services,
        "other.password_generator",
        tmp_path,
        {"length": 24, "count": 2, "symbols": True},
    )
    passwords = password_file.read_text().splitlines()
    assert len(passwords) == 2
    assert all(len(password) == 24 for password in passwords)
    assert password_file.stat().st_mode & 0o077 == 0
