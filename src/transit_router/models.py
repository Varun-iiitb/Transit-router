"""Typed in-memory representation of a GTFS static feed.

The GTFS data model is relational: a handful of CSV tables joined by string IDs.
The tables and their joins that matter for routing:

    routes  --(route_id)-->  trips  --(trip_id)-->  stop_times  --(stop_id)-->  stops
                               |
                               +--(service_id)-->  calendar

A *trip* is a single vehicle running through an ordered sequence of stops at
specific times. ``stop_times`` is the heart of the feed: it is the only table
that ties together *which* stop, on *which* trip, at *what* time, and in *what
order*. It is also by far the largest table (one row per stop visited by every
trip, every day's worth of trips collapsed into service patterns) — which is why
it is the table that actually matters for building a routing graph later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as _date
from typing import Optional

# GTFS calendar.txt column order, Monday-first. Used to map a Python
# ``date.weekday()`` (Monday == 0) onto the right boolean.
WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


@dataclass(slots=True)
class Stop:
    """A place where vehicles pick up or drop off passengers (stops.txt)."""

    stop_id: str
    name: str
    lat: Optional[float]
    lon: Optional[float]


@dataclass(slots=True)
class Route:
    """A group of trips presented to riders as a single service (routes.txt)."""

    route_id: str
    short_name: str
    long_name: str
    route_type: Optional[int]


@dataclass(slots=True)
class Trip:
    """A single run of a vehicle along a route on a given service (trips.txt)."""

    trip_id: str
    route_id: str
    service_id: str


@dataclass(slots=True)
class StopTime:
    """One stop visited by one trip (stop_times.txt) — the core routing record.

    Times are stored as **integer seconds since midnight** of the service day.
    GTFS times may exceed ``24:00:00`` to denote trips that run past midnight
    (e.g. ``25:30:00`` is 1:30 AM the next calendar day but still belongs to the
    prior service day). Keeping seconds-since-midnight as a plain int preserves
    that distinction and makes time arithmetic trivial.

    ``arrival_time`` / ``departure_time`` may be ``None`` for non-timepoint
    stops, where GTFS permits the time to be omitted.
    """

    trip_id: str
    stop_id: str
    arrival_time: Optional[int]
    departure_time: Optional[int]
    stop_sequence: int


@dataclass(slots=True)
class Calendar:
    """A service pattern: which days a ``service_id`` is active (calendar.txt)."""

    service_id: str
    monday: bool
    tuesday: bool
    wednesday: bool
    thursday: bool
    friday: bool
    saturday: bool
    sunday: bool
    start_date: str  # YYYYMMDD, inclusive
    end_date: str  # YYYYMMDD, inclusive

    def runs_on_weekday(self, weekday: int) -> bool:
        """Return True if the service runs on the given weekday (Mon=0..Sun=6).

        Note this checks only the day-of-week flags, not the start/end date
        window — date-range and calendar_dates.txt exceptions are out of scope
        for the loader at this stage.
        """
        return bool(getattr(self, WEEKDAYS[weekday]))


@dataclass(slots=True)
class CalendarDate:
    """A service exception for one date (calendar_dates.txt).

    ``exception_type`` is ``1`` (service *added* on this date) or ``2`` (service
    *removed* on this date). Exceptions override the calendar.txt rules.
    """

    service_id: str
    date: str  # YYYYMMDD
    exception_type: int


@dataclass(slots=True)
class Feed:
    """A fully loaded GTFS static feed held in memory.

    Lookup tables (stops, routes, trips, calendar) are keyed by their primary
    id. ``stop_times`` is a flat list — it has no single-column primary key and
    is consumed by iteration when the routing graph is built.
    """

    stops: dict[str, Stop]
    routes: dict[str, Route]
    trips: dict[str, Trip]
    stop_times: list[StopTime]
    calendar: dict[str, Calendar]
    calendar_dates: list[CalendarDate] = field(default_factory=list)

    def active_service_ids(self, on: _date) -> set[str]:
        """Service ids running on calendar date ``on``.

        Applies calendar.txt (weekday flags within the start/end date range),
        then overlays calendar_dates.txt exceptions (additions/removals) for that
        exact date. Returns the resulting active set.
        """
        ymd = f"{on.year:04d}{on.month:02d}{on.day:02d}"
        weekday = WEEKDAYS[on.weekday()]  # Monday == 0

        active: set[str] = set()
        for service_id, cal in self.calendar.items():
            if cal.start_date and ymd < cal.start_date:
                continue
            if cal.end_date and ymd > cal.end_date:
                continue
            if getattr(cal, weekday):
                active.add(service_id)

        # Exceptions override the weekly pattern for this specific date.
        for exc in self.calendar_dates:
            if exc.date != ymd:
                continue
            if exc.exception_type == 1:
                active.add(exc.service_id)
            elif exc.exception_type == 2:
                active.discard(exc.service_id)

        return active

    def active_trip_ids(self, on: _date) -> set[str]:
        """Trip ids whose service is active on calendar date ``on``."""
        active = self.active_service_ids(on)
        return {tid for tid, trip in self.trips.items() if trip.service_id in active}

    def summary(self) -> dict[str, int]:
        """Return counts of each entity, suitable for the CLI ``load`` output."""
        return {
            "stops": len(self.stops),
            "routes": len(self.routes),
            "trips": len(self.trips),
            "stop_time_events": len(self.stop_times),
            "services": len(self.calendar),
        }
