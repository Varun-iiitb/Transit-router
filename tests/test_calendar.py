"""Service-date awareness: calendar.txt + calendar_dates.txt and date-filtered routing."""

from datetime import date

import pytest

from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import load_feed
from transit_router.router import earliest_arrival, earliest_arrival_astar

from sample_feed import (
    make_exception_feed_zip,
    make_sample_feed_zip,
)


def H(h, m=0, s=0):
    return h * 3600 + m * 60 + s


# Reference dates (verified weekdays):
MON = date(2024, 6, 3)
THU = date(2024, 6, 6)
FRI = date(2024, 6, 7)
SAT = date(2024, 6, 8)
SUN = date(2024, 6, 9)


@pytest.fixture
def feed(tmp_path):
    return load_feed(make_sample_feed_zip(tmp_path))


@pytest.fixture
def graph(feed):
    return TimeExpandedGraph.build(feed)


# ----------------------------------------------------- active_service_ids rules
def test_weekday_vs_weekend_services(feed):
    # Sample feed: WEEKDAY = Mon-Fri, WEEKEND = Sat-Sun.
    assert feed.active_service_ids(FRI) == {"WEEKDAY"}
    assert feed.active_service_ids(MON) == {"WEEKDAY"}
    assert feed.active_service_ids(SAT) == {"WEEKEND"}
    assert feed.active_service_ids(SUN) == {"WEEKEND"}


def test_date_range_excludes_out_of_window(feed):
    # Calendar runs 2024-01-01..2024-12-31; a 2023 / 2025 date has no service.
    assert feed.active_service_ids(date(2023, 6, 7)) == set()
    assert feed.active_service_ids(date(2025, 6, 7)) == set()


def test_active_trip_ids(feed):
    assert feed.active_trip_ids(FRI) == {"T1", "T2"}  # weekday trips
    assert feed.active_trip_ids(SAT) == {"T3"}        # weekend (owl) trip


# ------------------------------------------------ calendar_dates.txt exceptions
def test_calendar_dates_override(tmp_path):
    feed = load_feed(make_exception_feed_zip(tmp_path))
    # Normal weekday -> WD active by the weekly pattern.
    assert feed.active_service_ids(THU) == {"WD"}
    # Exception removes WD on this Friday...
    assert feed.active_service_ids(FRI) == set()
    # ...and adds WD on this Saturday (despite Saturday not being a WD weekday).
    assert feed.active_service_ids(SAT) == {"WD"}


def test_calendar_dates_parsed(tmp_path):
    feed = load_feed(make_exception_feed_zip(tmp_path))
    assert len(feed.calendar_dates) == 2
    kinds = {(e.date, e.exception_type) for e in feed.calendar_dates}
    assert kinds == {("20240607", 2), ("20240608", 1)}


# --------------------------------------------- date-filtered routing (the fix)
def test_weekday_only_trip_excluded_on_weekend(graph, feed):
    # T1 (S1->S3, WEEKDAY) works on Friday but not on Saturday.
    fri = earliest_arrival(graph, "S1", "S3", H(8), active_trips=feed.active_trip_ids(FRI))
    sat = earliest_arrival(graph, "S1", "S3", H(8), active_trips=feed.active_trip_ids(SAT))
    assert fri is not None and fri.arrival_time == H(8, 30)
    assert sat is None  # no weekday service on a Saturday


def test_weekend_only_trip_excluded_on_weekday(graph, feed):
    # T3 (S3->S1 owl, WEEKEND) works on Saturday but not on Friday.
    sat = earliest_arrival(graph, "S3", "S1", H(23, 50), active_trips=feed.active_trip_ids(SAT))
    fri = earliest_arrival(graph, "S3", "S1", H(23, 50), active_trips=feed.active_trip_ids(FRI))
    assert sat is not None and sat.arrival_time == H(25, 30)
    assert fri is None  # no weekend service on a Friday


def test_no_cross_service_day_chaining(graph, feed):
    # Without date filtering the router can chain a WEEKDAY ride (T1) and the
    # WEEKEND owl (T3) — an impossible same-day journey. With service-date
    # filtering it cannot, because only one service is active per day.
    unfiltered = earliest_arrival(graph, "S1", "S1", H(8))  # origin==dest is trivial
    # Use a real cross-service path: S1 -> S2 is reachable by T1 (weekday) directly,
    # but reaching S1 again (a round trip) needs T3 (weekend). On a weekday, the
    # weekend leg is unavailable.
    # Concretely: on Friday you cannot get from S3 back to S1 at all (only T3 does).
    assert earliest_arrival(graph, "S3", "S1", H(8), active_trips=feed.active_trip_ids(FRI)) is None
    # On Saturday you can (via the owl), arriving after midnight.
    sat = earliest_arrival(graph, "S3", "S1", H(8), active_trips=feed.active_trip_ids(SAT))
    assert sat is not None and sat.arrival_time == H(25, 30)


def test_after_midnight_uses_service_day_trip(graph, feed):
    # The owl T3 departs 23:50 and arrives 25:30 (past midnight) — it belongs to
    # the service day it started on and is used when that day's service is active.
    sat = earliest_arrival(graph, "S3", "S1", H(23, 50), active_trips=feed.active_trip_ids(SAT))
    assert sat.arrival_time == H(25, 30)  # 01:30 next calendar day, same service day
    assert sat.arrival_time > 86400


def test_astar_respects_service_date(graph, feed):
    # A* must apply the same filter and stay consistent with Dijkstra.
    at = feed.active_trip_ids(SAT)
    assert earliest_arrival_astar(graph, feed, "S1", "S3", H(8), active_trips=at) is None
    assert earliest_arrival_astar(graph, feed, "S3", "S1", H(23, 50), active_trips=at).arrival_time == H(25, 30)
