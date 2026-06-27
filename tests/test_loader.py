"""Unit tests for the GTFS feed loader against the small sample feed."""

import zipfile

import pytest

from transit_router.gtfs import GTFSError, load_feed
from transit_router.models import Feed

from sample_feed import SAMPLE_TABLES, make_sample_feed_zip


@pytest.fixture
def feed(tmp_path) -> Feed:
    return load_feed(make_sample_feed_zip(tmp_path))


def test_summary_counts(feed):
    summary = feed.summary()
    assert summary["stops"] == 3
    assert summary["routes"] == 2
    assert summary["trips"] == 3
    assert summary["stop_time_events"] == 9
    assert summary["services"] == 2


def test_stops_parsed_with_coordinates(feed):
    downtown = feed.stops["S1"]
    assert downtown.name == "Downtown"
    assert downtown.lat == pytest.approx(40.7128)
    assert downtown.lon == pytest.approx(-74.0060)


def test_routes_parsed(feed):
    assert feed.routes["R1"].long_name == "Main Line"
    assert feed.routes["R2"].route_type == 3


def test_trips_link_route_and_service(feed):
    t3 = feed.trips["T3"]
    assert t3.route_id == "R2"
    assert t3.service_id == "WEEKEND"


def test_stop_times_store_seconds_since_midnight(feed):
    t1_first = next(
        st for st in feed.stop_times if st.trip_id == "T1" and st.stop_sequence == 1
    )
    assert t1_first.arrival_time == 8 * 3600
    assert t1_first.departure_time == 8 * 3600


def test_after_midnight_stop_times_exceed_86400(feed):
    owl = sorted(
        (st for st in feed.stop_times if st.trip_id == "T3"),
        key=lambda st: st.stop_sequence,
    )
    assert [st.arrival_time for st in owl] == [
        23 * 3600 + 50 * 60,  # 23:50:00
        24 * 3600 + 10 * 60,  # 24:10:00 -> past midnight
        25 * 3600 + 30 * 60,  # 25:30:00
    ]
    # Times are monotonic across midnight precisely because we don't wrap at 24h.
    assert owl[0].arrival_time < owl[1].arrival_time < owl[2].arrival_time


def test_blank_stop_time_is_none(feed):
    middle = next(
        st for st in feed.stop_times if st.trip_id == "T2" and st.stop_sequence == 2
    )
    assert middle.arrival_time is None
    assert middle.departure_time is None


def test_calendar_day_flags(feed):
    weekday = feed.calendar["WEEKDAY"]
    assert weekday.monday is True
    assert weekday.saturday is False
    # Monday == 0 .. Sunday == 6
    assert weekday.runs_on_weekday(0) is True
    assert weekday.runs_on_weekday(5) is False

    weekend = feed.calendar["WEEKEND"]
    assert weekend.runs_on_weekday(5) is True
    assert weekend.runs_on_weekday(0) is False


def test_bom_and_header_whitespace_are_tolerated(tmp_path):
    # Re-write stops.txt with a BOM and padded headers to ensure robust parsing.
    path = tmp_path / "bom.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            "stops.txt",
            "﻿ stop_id , stop_name , stop_lat , stop_lon \nS1,Downtown,40.0,-74.0\n",
        )
        for name in ("routes.txt", "trips.txt", "stop_times.txt"):
            rows = SAMPLE_TABLES[name]
            zf.writestr(name, "\n".join(",".join(r) for r in rows) + "\n")
    feed = load_feed(path)
    assert "S1" in feed.stops
    assert feed.stops["S1"].name == "Downtown"


def test_missing_required_file_raises(tmp_path):
    path = tmp_path / "incomplete.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("stops.txt", "stop_id,stop_name\nS1,Downtown\n")
    with pytest.raises(GTFSError, match="missing required file"):
        load_feed(path)


def test_bad_zip_raises(tmp_path):
    path = tmp_path / "not_a_zip.zip"
    path.write_text("this is not a zip")
    with pytest.raises(GTFSError, match="valid zip"):
        load_feed(path)


def test_missing_path_raises(tmp_path):
    with pytest.raises(GTFSError, match="not found"):
        load_feed(tmp_path / "does_not_exist.zip")
