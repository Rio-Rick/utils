from __future__ import annotations

import math

import pytest

from app.core.formatting import human_bitrate, human_duration, human_size, parse_timecode, reduction_text, timecode


@pytest.mark.parametrize(
    ("value", "text"),
    [(800, "800 b/s"), (999.4, "999 b/s"), (999.5, "1 kb/s"), (128_000, "128 kb/s"), (999_499, "999 kb/s"), (999_500, "1.0 Mb/s"),
     (4_500_000, "4.5 Mb/s"), (0, "-"), (-1, "-"), (math.nan, "-"), (math.inf, "-")],
)
def test_human_bitrate(value, text):
    assert human_bitrate(value) == text


@pytest.mark.parametrize(
    ("value", "text"),
    [(0, "0 B"), (1023, "1023 B"), (1024, "1.0 KB"), (1536, "1.5 KB"), (5 * 1024**2, "5.0 MB"), (1024**3 * 2.5, "2.5 GB"),
     (-2048, "-2.0 KB"), (math.nan, "-"), (math.inf, "-")],
)
def test_human_size(value, text):
    assert human_size(value) == text


def test_human_size_never_prints_1024_of_a_unit():
    assert human_size(1024 * 1024 - 1) == "1.0 MB"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0.42, "420 ms"), (5, "5.0 s"), (75, "1 min 15 s"), (3725, "1 h 02 min"), (-1, "-"), (math.nan, "-")],
)
def test_human_duration(seconds, text):
    assert human_duration(seconds) == text


def test_timecode_rounds_down_without_fraction_and_pads():
    assert timecode(3725.9) == "01:02:05"
    assert timecode(3725.5, fraction=True) == "01:02:05.500"
    assert timecode(-3) == "00:00:00" and timecode(math.nan) == "00:00:00"


def test_reduction_text():
    assert reduction_text(1000, 280) == "\u221272%"
    assert reduction_text(1000, 1120) == "+12%"
    assert reduction_text(1000, 1001) == "0%"
    assert reduction_text(0, 10) == "-"


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90", 90.0), ("90.5", 90.5), (".5", 0.5), ("1:30", 90.0), ("01:02:03", 3723.0), ("1:02:03.25", 3723.25), ("90:00", 5400.0),
     ("1h2m3s", 3723.0), ("1m30s", 90.0), ("45s", 45.0), ("2h", 7200.0), ("1.5s", 1.5), ("  1 : 30 ", 90.0), ("1M30S", 90.0)],
)
def test_parse_timecode_accepts_common_notations(text, seconds):
    assert parse_timecode(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["", "  ", "abc", "-5", "1:75", "1:61:00", "1:2:3:4", "1.5:30", "1h30", "m", "1e3", "nan", "inf", "99999999999"])
def test_parse_timecode_rejects_garbage(text):
    with pytest.raises(ValueError):
        parse_timecode(text)


def test_parse_timecode_round_trips_timecode():
    for value in (0, 59, 61, 3599, 3600, 86399):
        assert parse_timecode(timecode(value)) == value
