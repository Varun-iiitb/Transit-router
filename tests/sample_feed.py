"""A tiny but representative GTFS feed used across the tests.

It contains two routes, three trips and a deliberate after-midnight ("owl")
trip whose stop_times exceed 24:00:00, so the 24:00:00+ edge case is exercised
end-to-end by the loader tests.
"""

from __future__ import annotations

from pathlib import Path

from transit_router.gtfs import write_sample_feed

SAMPLE_TABLES: dict[str, list[list[str]]] = {
    "stops.txt": [
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        ["S1", "Downtown", "40.7128", "-74.0060"],
        ["S2", "Midtown", "40.7549", "-73.9840"],
        ["S3", "Uptown", "40.8116", "-73.9465"],
    ],
    "routes.txt": [
        ["route_id", "route_short_name", "route_long_name", "route_type"],
        ["R1", "1", "Main Line", "3"],
        ["R2", "N", "Night Owl", "3"],
    ],
    "trips.txt": [
        ["trip_id", "route_id", "service_id"],
        ["T1", "R1", "WEEKDAY"],
        ["T2", "R1", "WEEKDAY"],
        ["T3", "R2", "WEEKEND"],  # the after-midnight owl trip
    ],
    "stop_times.txt": [
        [
            "trip_id",
            "stop_id",
            "arrival_time",
            "departure_time",
            "stop_sequence",
        ],
        # Trip T1 — morning
        ["T1", "S1", "08:00:00", "08:00:00", "1"],
        ["T1", "S2", "08:15:00", "08:16:00", "2"],
        ["T1", "S3", "08:30:00", "08:30:00", "3"],
        # Trip T2 — midday, with a non-timepoint middle stop (blank times)
        ["T2", "S1", "12:00:00", "12:00:00", "1"],
        ["T2", "S2", "", "", "2"],
        ["T2", "S3", "12:30:00", "12:30:00", "3"],
        # Trip T3 — owl service crossing midnight (times exceed 24:00:00)
        ["T3", "S3", "23:50:00", "23:50:00", "1"],
        ["T3", "S2", "24:10:00", "24:10:00", "2"],
        ["T3", "S1", "25:30:00", "25:30:00", "3"],
    ],
    "calendar.txt": [
        [
            "service_id",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
            "start_date",
            "end_date",
        ],
        ["WEEKDAY", "1", "1", "1", "1", "1", "0", "0", "20240101", "20241231"],
        ["WEEKEND", "0", "0", "0", "0", "0", "1", "1", "20240101", "20241231"],
    ],
}


def make_sample_feed_zip(directory: Path) -> Path:
    """Write the sample feed zip into ``directory`` and return its path."""
    return write_sample_feed(directory / "sample_gtfs.zip", SAMPLE_TABLES)


# A second, purpose-built feed for exercising transfer edges. The three stops in
# SAMPLE_TABLES are kilometres apart (real NYC coordinates), so they never produce
# a within-200m transfer. Here, stops A and B are ~111m apart while C and D are
# far away, so exactly one walking transfer (A arrival -> B departure) should form.
TRANSFER_TABLES: dict[str, list[list[str]]] = {
    "stops.txt": [
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        ["A", "Alpha", "40.000000", "-74.000000"],
        ["B", "Bravo", "40.001000", "-74.000000"],  # ~111 m north of A
        ["C", "Charlie", "40.500000", "-74.000000"],  # ~55 km away
        ["D", "Delta", "40.600000", "-74.000000"],  # ~67 km away
    ],
    "routes.txt": [
        ["route_id", "route_short_name", "route_long_name", "route_type"],
        ["RP", "P", "Route P", "3"],
        ["RQ", "Q", "Route Q", "3"],
    ],
    "trips.txt": [
        ["trip_id", "route_id", "service_id"],
        ["P", "RP", "WK"],
        ["Q", "RQ", "WK"],
    ],
    "stop_times.txt": [
        ["trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence"],
        # Trip P ends with an arrival at A at 08:00:00.
        ["P", "C", "", "07:00:00", "1"],
        ["P", "A", "08:00:00", "", "2"],
        # Trip Q departs B at 08:05:00 — catchable after a ~80s walk from A.
        ["Q", "B", "", "08:05:00", "1"],
        ["Q", "D", "08:30:00", "", "2"],
    ],
    "calendar.txt": [
        [
            "service_id",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
            "start_date",
            "end_date",
        ],
        ["WK", "1", "1", "1", "1", "1", "1", "1", "20240101", "20241231"],
    ],
}


def make_transfer_feed_zip(directory: Path) -> Path:
    """Write the transfer-test feed zip into ``directory`` and return its path."""
    return write_sample_feed(directory / "transfer_gtfs.zip", TRANSFER_TABLES)


# A feed for testing realtime delays causing a *missed connection*. A rider goes
# X -(trip P)-> A, walks ~111m to B, and boards a Q trip to Y. Two Q trips depart
# B (08:05 and 08:20), so a delay on P that blows the 08:05 connection still has
# a fallback at 08:20 — letting tests see the itinerary shift to the later trip.
DELAY_TABLES: dict[str, list[list[str]]] = {
    "stops.txt": [
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        ["X", "Origin", "40.500000", "-74.000000"],  # far from A/B
        ["A", "Alpha", "40.000000", "-74.000000"],
        ["B", "Bravo", "40.001000", "-74.000000"],  # ~111 m from A
        ["Y", "Dest", "40.600000", "-74.000000"],  # far
    ],
    "routes.txt": [
        ["route_id", "route_short_name", "route_long_name", "route_type"],
        ["RP", "P", "Route P", "3"],
        ["RQ", "Q", "Route Q", "3"],
    ],
    "trips.txt": [
        ["trip_id", "route_id", "service_id"],
        ["P", "RP", "WK"],
        ["Q1", "RQ", "WK"],
        ["Q2", "RQ", "WK"],
    ],
    "stop_times.txt": [
        ["trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence"],
        ["P", "X", "", "07:00:00", "1"],
        ["P", "A", "08:00:00", "", "2"],
        ["Q1", "B", "", "08:05:00", "1"],
        ["Q1", "Y", "08:30:00", "", "2"],
        ["Q2", "B", "", "08:20:00", "1"],
        ["Q2", "Y", "08:45:00", "", "2"],
    ],
    "calendar.txt": [
        [
            "service_id",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
            "start_date",
            "end_date",
        ],
        ["WK", "1", "1", "1", "1", "1", "1", "1", "20240101", "20241231"],
    ],
}


def make_delay_feed_zip(directory: Path) -> Path:
    """Write the delay-test feed zip into ``directory`` and return its path."""
    return write_sample_feed(directory / "delay_gtfs.zip", DELAY_TABLES)


# A feed with calendar_dates.txt exceptions, to test that they override the
# weekly calendar.txt pattern. Service WD runs Mon-Fri; then:
#   * 2024-06-07 (a Friday)   -> WD REMOVED (exception_type 2)
#   * 2024-06-08 (a Saturday) -> WD ADDED   (exception_type 1)
EXCEPTION_TABLES: dict[str, list[list[str]]] = {
    "stops.txt": [
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        ["P1", "Park", "40.0", "-74.0"],
        ["P2", "Plaza", "40.01", "-74.0"],
    ],
    "routes.txt": [
        ["route_id", "route_short_name", "route_long_name", "route_type"],
        ["RW", "W", "Weekday Line", "3"],
    ],
    "trips.txt": [
        ["trip_id", "route_id", "service_id"],
        ["WT", "RW", "WD"],
    ],
    "stop_times.txt": [
        ["trip_id", "stop_id", "arrival_time", "departure_time", "stop_sequence"],
        ["WT", "P1", "09:00:00", "09:00:00", "1"],
        ["WT", "P2", "09:20:00", "09:20:00", "2"],
    ],
    "calendar.txt": [
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday",
         "saturday", "sunday", "start_date", "end_date"],
        ["WD", "1", "1", "1", "1", "1", "0", "0", "20240101", "20241231"],
    ],
    "calendar_dates.txt": [
        ["service_id", "date", "exception_type"],
        ["WD", "20240607", "2"],  # remove WD on this Friday
        ["WD", "20240608", "1"],  # add WD on this Saturday
    ],
}


def make_exception_feed_zip(directory: Path) -> Path:
    """Write the calendar-exception feed zip into ``directory``; return its path."""
    return write_sample_feed(directory / "exception_gtfs.zip", EXCEPTION_TABLES)
