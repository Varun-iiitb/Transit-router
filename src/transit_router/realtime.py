"""GTFS-Realtime (TripUpdates) ingestion.

The realtime feed is a Protocol Buffer (parsed with ``gtfs-realtime-bindings``).
A :class:`DelayStore` holds the *current* per-(trip, stop) delays in seconds.

Design choice — a separate store, not a rebuilt graph
-----------------------------------------------------
Delays are kept in a small mutable :class:`DelayStore` that the router consults
at search time; the static time-expanded graph is **never rebuilt** on a poll.
Rebuilding would mean re-parsing every trip and re-wiring hundreds of thousands
of edges every ~30 seconds, just to nudge some timestamps. Instead the graph
stays immutable (scheduled) and a delay shifts an edge's *effective* weight on
the fly: ``effective_time(event) = scheduled_time(event) + delay(trip, stop)``.
Polling becomes an O(updates) dictionary swap, and routing reads the dictionary.
This cleanly separates the slow-changing topology (the schedule) from the
fast-changing state (live delays).
"""

from __future__ import annotations

import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Optional

from transit_router.models import Feed

try:  # The protobuf bindings are only needed for parsing/serialising.
    from google.transit import gtfs_realtime_pb2
except ImportError:  # pragma: no cover - exercised only when dep is absent
    gtfs_realtime_pb2 = None


def _require_bindings() -> None:
    if gtfs_realtime_pb2 is None:  # pragma: no cover
        raise RuntimeError(
            "gtfs-realtime-bindings is not installed; run `pip install gtfs-realtime-bindings`"
        )


class DelayStore:
    """Current delays in seconds, keyed by ``(trip_id, stop_id)``.

    A missing key means "no information" — treated as on time (0). Positive is
    late, negative is early.
    """

    def __init__(self) -> None:
        self._delays: dict[tuple[str, str], int] = {}

    def get(self, trip_id: Optional[str], stop_id: str) -> int:
        if trip_id is None:
            return 0
        return self._delays.get((trip_id, stop_id), 0)

    def set(self, trip_id: str, stop_id: str, delay: int) -> None:
        self._delays[(trip_id, stop_id)] = delay

    def clear(self) -> None:
        self._delays.clear()

    def items(self) -> Iterable[tuple[tuple[str, str], int]]:
        return self._delays.items()

    def delayed_trips(self) -> set[str]:
        """Trip ids with at least one non-zero delay entry."""
        return {trip_id for (trip_id, _stop), delay in self._delays.items() if delay != 0}

    def __len__(self) -> int:
        return len(self._delays)

    def __bool__(self) -> bool:
        return bool(self._delays)

    def ingest(self, feed_message, static_feed: Optional[Feed] = None) -> "DelayStore":
        """Replace the store's contents from a parsed ``FeedMessage``."""
        self.clear()
        for trip_id, stop_id, delay in extract_delays(feed_message, static_feed):
            self._delays[(trip_id, stop_id)] = delay
        return self


# ------------------------------------------------------------------ parsing
def parse_feed(data: bytes):
    """Parse raw protobuf bytes into a GTFS-Realtime ``FeedMessage``."""
    _require_bindings()
    message = gtfs_realtime_pb2.FeedMessage()
    message.ParseFromString(data)
    return message


def _stop_time_update_delay(stu) -> Optional[int]:
    """Extract a single delay (seconds) from a StopTimeUpdate, or ``None``.

    Prefers the departure delay (what matters for boarding downstream), falling
    back to the arrival delay.
    """
    if stu.HasField("departure") and stu.departure.HasField("delay"):
        return stu.departure.delay
    if stu.HasField("arrival") and stu.arrival.HasField("delay"):
        return stu.arrival.delay
    return None


def _ordered_trip_stops(feed: Feed) -> dict[str, list[tuple[int, str]]]:
    """Map each trip_id to its ``(stop_sequence, stop_id)`` list, in order."""
    by_trip: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for st in feed.stop_times:
        by_trip[st.trip_id].append((st.stop_sequence, st.stop_id))
    for stops in by_trip.values():
        stops.sort()
    return by_trip


def extract_delays(
    feed_message, static_feed: Optional[Feed] = None
) -> list[tuple[str, str, int]]:
    """Flatten a ``FeedMessage`` into ``(trip_id, stop_id, delay_seconds)`` rows.

    GTFS-Realtime delays *propagate*: a StopTimeUpdate applies to that stop and
    every following stop on the trip until the next update. When ``static_feed``
    is supplied we replay the trip's stop sequence and carry each delay forward,
    matching the spec. Without it we only emit the explicitly-listed stops.
    """
    ordered = _ordered_trip_stops(static_feed) if static_feed else {}
    rows: list[tuple[str, str, int]] = []

    for entity in feed_message.entity:
        if not entity.HasField("trip_update"):
            continue
        trip_update = entity.trip_update
        trip_id = trip_update.trip.trip_id

        by_sequence: dict[int, int] = {}
        by_stop_id: dict[str, int] = {}
        for stu in trip_update.stop_time_update:
            delay = _stop_time_update_delay(stu)
            if delay is None:
                continue
            if stu.stop_id:
                by_stop_id[stu.stop_id] = delay
            if stu.HasField("stop_sequence"):
                by_sequence[stu.stop_sequence] = delay

        trip_stops = ordered.get(trip_id)
        if trip_stops:
            current: Optional[int] = None
            for sequence, stop_id in trip_stops:
                if sequence in by_sequence:
                    current = by_sequence[sequence]
                elif stop_id in by_stop_id:
                    current = by_stop_id[stop_id]
                if current is not None:
                    rows.append((trip_id, stop_id, current))
        else:
            for stop_id, delay in by_stop_id.items():
                rows.append((trip_id, stop_id, delay))

    return rows


# ------------------------------------------------------------------ fetching
def fetch_bytes(source: str, timeout: float = 30.0) -> bytes:
    """Fetch the realtime feed bytes from a local file path or an HTTP(S) URL."""
    path = Path(source)
    if path.exists():
        return path.read_bytes()
    with urllib.request.urlopen(source, timeout=timeout) as response:  # noqa: S310
        return response.read()


def poll_once(
    source: str, static_feed: Optional[Feed] = None, timeout: float = 30.0
) -> tuple[DelayStore, object]:
    """Fetch a TripUpdates feed once and return ``(DelayStore, FeedMessage)``."""
    message = parse_feed(fetch_bytes(source, timeout=timeout))
    store = DelayStore().ingest(message, static_feed)
    return store, message


# ----------------------------------------------------- test/demo construction
def build_trip_updates(updates: Iterable[tuple[str, Iterable[tuple[str, int]]]]) -> bytes:
    """Serialise a TripUpdates ``FeedMessage`` from simple Python data.

    ``updates`` is an iterable of ``(trip_id, [(stop_id, delay_seconds), ...])``.
    Useful for tests and for generating a local sample feed to demo offline.
    """
    _require_bindings()
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.timestamp = 0
    for i, (trip_id, stop_delays) in enumerate(updates):
        entity = message.entity.add()
        entity.id = f"update-{i}"
        trip_update = entity.trip_update
        trip_update.trip.trip_id = trip_id
        for stop_id, delay in stop_delays:
            stu = trip_update.stop_time_update.add()
            stu.stop_id = stop_id
            stu.arrival.delay = delay
            stu.departure.delay = delay
    return message.SerializeToString()
