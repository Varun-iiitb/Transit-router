"""transit-router: a transit routing engine built on GTFS static feeds."""

from transit_router.graph import (
    Edge,
    GraphConfig,
    Node,
    TimeExpandedGraph,
    haversine_m,
)
from transit_router.models import (
    Calendar,
    CalendarDate,
    Feed,
    Route,
    Stop,
    StopTime,
    Trip,
)
from transit_router.realtime import (
    DelayStore,
    build_trip_updates,
    extract_delays,
    fetch_bytes,
    parse_feed,
    poll_once,
)
from transit_router.router import (
    GeoHeuristic,
    Journey,
    Leg,
    PlanResult,
    compute_max_speed,
    earliest_arrival,
    earliest_arrival_astar,
    format_journey,
    format_seconds,
    plan,
)

__version__ = "0.1.0"

__all__ = [
    "Calendar",
    "CalendarDate",
    "DelayStore",
    "Edge",
    "Feed",
    "GeoHeuristic",
    "GraphConfig",
    "Journey",
    "Leg",
    "Node",
    "PlanResult",
    "Route",
    "Stop",
    "StopTime",
    "TimeExpandedGraph",
    "Trip",
    "build_trip_updates",
    "compute_max_speed",
    "earliest_arrival",
    "earliest_arrival_astar",
    "extract_delays",
    "fetch_bytes",
    "format_journey",
    "format_seconds",
    "haversine_m",
    "parse_feed",
    "plan",
    "poll_once",
    "__version__",
]
