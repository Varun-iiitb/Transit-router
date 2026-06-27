"""Unit tests for GTFS time parsing — the 24:00:00+ edge case in particular."""

import pytest

from transit_router.gtfs import GTFSError, parse_gtfs_time


@pytest.mark.parametrize(
    "value,expected",
    [
        ("00:00:00", 0),
        ("08:30:00", 8 * 3600 + 30 * 60),
        ("23:59:59", 23 * 3600 + 59 * 60 + 59),
        # The classic GTFS quirk: hours >= 24 for service past midnight.
        ("24:00:00", 86400),
        ("25:30:00", 25 * 3600 + 30 * 60),
        ("27:45:15", 27 * 3600 + 45 * 60 + 15),
        # Whitespace is tolerated.
        ("  09:05:00  ", 9 * 3600 + 5 * 60),
    ],
)
def test_parse_valid_times(value, expected):
    assert parse_gtfs_time(value) == expected


@pytest.mark.parametrize("value", ["", "   ", None])
def test_blank_times_are_none(value):
    assert parse_gtfs_time(value) is None


def test_after_midnight_is_distinct_from_same_clock_time():
    # 00:30:00 (early this service day) must differ from 24:30:00 (next calendar
    # day, same service day) — the whole point of storing raw seconds.
    assert parse_gtfs_time("24:30:00") == parse_gtfs_time("00:30:00") + 86400


@pytest.mark.parametrize(
    "value",
    [
        "8:30",  # missing seconds field
        "08:60:00",  # minutes out of range
        "08:00:60",  # seconds out of range
        "ab:cd:ef",  # non-integer
        "-1:00:00",  # negative hour
    ],
)
def test_invalid_times_raise(value):
    with pytest.raises(GTFSError):
        parse_gtfs_time(value)
