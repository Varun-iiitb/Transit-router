"""Load a GTFS static feed (a zip of CSV files) into typed in-memory structures.

Only the subset of files needed for routing is parsed: stops, routes, trips,
stop_times and calendar. Unknown columns and unknown files are ignored, and
optional columns are tolerated when absent.
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path
from typing import Iterable, Iterator, Optional

from transit_router.models import (
    Calendar,
    CalendarDate,
    Feed,
    Route,
    Stop,
    StopTime,
    Trip,
)

SECONDS_PER_HOUR = 3600
SECONDS_PER_MINUTE = 60


class GTFSError(Exception):
    """Raised when a feed is missing required files or is malformed."""


def parse_gtfs_time(value: Optional[str]) -> Optional[int]:
    """Parse a GTFS ``HH:MM:SS`` time into integer seconds since midnight.

    GTFS times are measured from "noon minus 12h" of the service day (i.e.
    midnight, ignoring DST). Crucially, the hour field may be **24 or greater**
    to represent trips that extend past midnight while still belonging to the
    previous service day. For example::

        parse_gtfs_time("08:30:00")  -> 30600    # 8:30 AM
        parse_gtfs_time("24:00:00")  -> 86400    # midnight, next calendar day
        parse_gtfs_time("25:30:00")  -> 91800    # 1:30 AM, next calendar day

    Empty / missing values (allowed for non-timepoint stops) return ``None``.
    Hours are not clamped to 24; minutes and seconds must be in 0..59.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None

    parts = text.split(":")
    if len(parts) != 3:
        raise GTFSError(f"Invalid GTFS time {value!r}: expected HH:MM:SS")
    try:
        hours, minutes, seconds = (int(p) for p in parts)
    except ValueError as exc:
        raise GTFSError(f"Invalid GTFS time {value!r}: non-integer field") from exc

    if hours < 0 or not (0 <= minutes < 60) or not (0 <= seconds < 60):
        raise GTFSError(f"Invalid GTFS time {value!r}: field out of range")

    return hours * SECONDS_PER_HOUR + minutes * SECONDS_PER_MINUTE + seconds


def _parse_float(value: Optional[str]) -> Optional[float]:
    if value is None or not value.strip():
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise GTFSError(f"Invalid float value {value!r}") from exc


def _parse_int(value: Optional[str]) -> Optional[int]:
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise GTFSError(f"Invalid int value {value!r}") from exc


def _parse_bool(value: Optional[str]) -> bool:
    """GTFS uses ``1`` / ``0`` for calendar day flags."""
    return (value or "").strip() == "1"


def _read_table(zf: zipfile.ZipFile, name: str, *, required: bool) -> Iterator[dict]:
    """Yield each row of a CSV file inside the zip as a dict.

    Uses ``utf-8-sig`` to transparently strip a UTF-8 BOM, which some agencies
    emit at the start of their CSV files. Header whitespace is stripped so that
    `` stop_id`` and ``stop_id`` are treated alike.
    """
    if name not in zf.namelist():
        if required:
            raise GTFSError(f"Feed is missing required file: {name}")
        return

    with zf.open(name) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        reader = csv.DictReader(text)
        if reader.fieldnames:
            reader.fieldnames = [f.strip() for f in reader.fieldnames]
        for row in reader:
            yield row


def _load_stops(zf: zipfile.ZipFile) -> dict[str, Stop]:
    stops: dict[str, Stop] = {}
    for row in _read_table(zf, "stops.txt", required=True):
        stop_id = (row.get("stop_id") or "").strip()
        if not stop_id:
            continue
        stops[stop_id] = Stop(
            stop_id=stop_id,
            name=(row.get("stop_name") or "").strip(),
            lat=_parse_float(row.get("stop_lat")),
            lon=_parse_float(row.get("stop_lon")),
        )
    return stops


def _load_routes(zf: zipfile.ZipFile) -> dict[str, Route]:
    routes: dict[str, Route] = {}
    for row in _read_table(zf, "routes.txt", required=True):
        route_id = (row.get("route_id") or "").strip()
        if not route_id:
            continue
        routes[route_id] = Route(
            route_id=route_id,
            short_name=(row.get("route_short_name") or "").strip(),
            long_name=(row.get("route_long_name") or "").strip(),
            route_type=_parse_int(row.get("route_type")),
        )
    return routes


def _load_trips(zf: zipfile.ZipFile) -> dict[str, Trip]:
    trips: dict[str, Trip] = {}
    for row in _read_table(zf, "trips.txt", required=True):
        trip_id = (row.get("trip_id") or "").strip()
        if not trip_id:
            continue
        trips[trip_id] = Trip(
            trip_id=trip_id,
            route_id=(row.get("route_id") or "").strip(),
            service_id=(row.get("service_id") or "").strip(),
        )
    return trips


def _load_stop_times(zf: zipfile.ZipFile) -> list[StopTime]:
    stop_times: list[StopTime] = []
    for row in _read_table(zf, "stop_times.txt", required=True):
        trip_id = (row.get("trip_id") or "").strip()
        stop_id = (row.get("stop_id") or "").strip()
        if not trip_id or not stop_id:
            continue
        sequence = _parse_int(row.get("stop_sequence"))
        if sequence is None:
            raise GTFSError(
                f"stop_times row for trip {trip_id!r} is missing stop_sequence"
            )
        stop_times.append(
            StopTime(
                trip_id=trip_id,
                stop_id=stop_id,
                arrival_time=parse_gtfs_time(row.get("arrival_time")),
                departure_time=parse_gtfs_time(row.get("departure_time")),
                stop_sequence=sequence,
            )
        )
    return stop_times


def _load_calendar(zf: zipfile.ZipFile) -> dict[str, Calendar]:
    calendar: dict[str, Calendar] = {}
    for row in _read_table(zf, "calendar.txt", required=False):
        service_id = (row.get("service_id") or "").strip()
        if not service_id:
            continue
        calendar[service_id] = Calendar(
            service_id=service_id,
            monday=_parse_bool(row.get("monday")),
            tuesday=_parse_bool(row.get("tuesday")),
            wednesday=_parse_bool(row.get("wednesday")),
            thursday=_parse_bool(row.get("thursday")),
            friday=_parse_bool(row.get("friday")),
            saturday=_parse_bool(row.get("saturday")),
            sunday=_parse_bool(row.get("sunday")),
            start_date=(row.get("start_date") or "").strip(),
            end_date=(row.get("end_date") or "").strip(),
        )
    return calendar


def _load_calendar_dates(zf: zipfile.ZipFile) -> list[CalendarDate]:
    exceptions: list[CalendarDate] = []
    for row in _read_table(zf, "calendar_dates.txt", required=False):
        service_id = (row.get("service_id") or "").strip()
        date = (row.get("date") or "").strip()
        exception_type = _parse_int(row.get("exception_type"))
        if not service_id or not date or exception_type is None:
            continue
        exceptions.append(CalendarDate(service_id, date, exception_type))
    return exceptions


def load_feed(path: str | Path) -> Feed:
    """Load and parse a GTFS static feed zip into a :class:`Feed`.

    Raises :class:`GTFSError` if the path is not a valid zip or a required file
    (stops, routes, trips, stop_times) is missing. ``calendar.txt`` is treated
    as optional because some feeds express service entirely via
    ``calendar_dates.txt`` (not yet parsed).
    """
    feed_path = Path(path)
    if not feed_path.exists():
        raise GTFSError(f"Feed not found: {feed_path}")

    try:
        zf = zipfile.ZipFile(feed_path)
    except zipfile.BadZipFile as exc:
        raise GTFSError(f"Not a valid zip file: {feed_path}") from exc

    with zf:
        return Feed(
            stops=_load_stops(zf),
            routes=_load_routes(zf),
            trips=_load_trips(zf),
            stop_times=_load_stop_times(zf),
            calendar=_load_calendar(zf),
            calendar_dates=_load_calendar_dates(zf),
        )


def write_sample_feed(path: str | Path, tables: dict[str, Iterable[Iterable[str]]]) -> Path:
    """Write a minimal GTFS zip from in-memory rows. Used by tests and demos.

    ``tables`` maps a filename (e.g. ``"stops.txt"``) to an iterable of rows,
    where the first row is the header. Returns the path written.
    """
    out = Path(path)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for filename, rows in tables.items():
            buffer = io.StringIO()
            writer = csv.writer(buffer, lineterminator="\n")
            writer.writerows(rows)
            zf.writestr(filename, buffer.getvalue())
    return out
