"""FastAPI routing service (deployed to Cloud Run).

Endpoints:
    POST /route   — plan an earliest-arrival journey (optionally with live delays)
    GET  /health  — liveness/readiness probe

The service builds the time-expanded graph once at startup and keeps it in
memory. On each ``/route`` request it (optionally) loads the *current* delays
from Redis in a single round trip, runs the router, and records the query to
BigQuery via a background task so analytics never blocks the response.

Two entry points:
    create_app(...)            — explicit dependency injection (used by tests).
    create_production_app()     — factory reading Settings + wiring GCP backends
                                  (used by uvicorn via `--factory`).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from transit_router import __version__
from transit_router.gcp.bigquery_sink import NullQuerySink, build_query_record
from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import GTFSError, load_feed, parse_gtfs_time
from transit_router.models import Feed
from transit_router.router import (
    compute_max_speed,
    earliest_arrival,
    earliest_arrival_astar,
    format_seconds,
)


# ------------------------------------------------------------------- schemas
class RouteRequest(BaseModel):
    origin: str = Field(..., description="Origin stop_id")
    destination: str = Field(..., description="Destination stop_id")
    date: str = Field(..., description="Service date YYYY-MM-DD (which day's trips run)")
    departure_time: str = Field(..., description="HH:MM or HH:MM:SS (hours may exceed 24)")
    algorithm: str = Field("astar", description="'dijkstra' or 'astar'")
    use_realtime: bool = Field(True, description="Apply live delays from Redis")


class LegModel(BaseModel):
    kind: str
    from_stop: str
    to_stop: str
    from_stop_name: str
    to_stop_name: str
    departure: str
    arrival: str
    trip_id: Optional[str] = None
    route: Optional[str] = None


class RouteResponse(BaseModel):
    found: bool
    origin: str
    destination: str
    service_date: str
    requested_departure: str
    arrival_time: Optional[str] = None
    arrival_seconds: Optional[int] = None
    total_seconds: Optional[int] = None
    used_realtime: bool = False
    delayed_trips: int = 0
    legs: list[LegModel] = []
    latency_ms: float = 0.0


class HealthResponse(BaseModel):
    status: str
    version: str
    graph_nodes: int
    graph_edges: int
    realtime_available: bool


class StopModel(BaseModel):
    id: str
    name: str
    lat: float
    lon: float


class StopsResponse(BaseModel):
    count: int
    stops: list[StopModel]


_WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


def _load_index_html() -> str:
    try:
        return _WEB_INDEX.read_text(encoding="utf-8")
    except OSError:
        return "<!doctype html><title>transit-router</title><p>Frontend not bundled.</p>"


# ------------------------------------------------------------------ helpers
def _normalize_time(value: str) -> str:
    return value + ":00" if value.count(":") == 1 else value


def _stop_name(feed: Feed, stop_id: str) -> str:
    stop = feed.stops.get(stop_id)
    return stop.name if stop and stop.name else stop_id


def _route_label(feed: Feed, trip_id: Optional[str]) -> Optional[str]:
    if trip_id is None:
        return None
    trip = feed.trips.get(trip_id)
    if not trip:
        return None
    route = feed.routes.get(trip.route_id)
    if not route:
        return trip.route_id
    return " ".join(p for p in (route.short_name, route.long_name) if p) or route.route_id


def _legs_to_models(feed: Feed, journey) -> list[LegModel]:
    return [
        LegModel(
            kind=leg.kind,
            from_stop=leg.from_stop,
            to_stop=leg.to_stop,
            from_stop_name=_stop_name(feed, leg.from_stop),
            to_stop_name=_stop_name(feed, leg.to_stop),
            departure=format_seconds(leg.dep_time),
            arrival=format_seconds(leg.arr_time),
            trip_id=leg.trip_id,
            route=_route_label(feed, leg.trip_id),
        )
        for leg in journey.legs
    ]


# ----------------------------------------------------------------- app factory
def create_app(
    graph: TimeExpandedGraph,
    feed: Feed,
    delay_provider=None,
    query_sink=None,
    max_speed: Optional[float] = None,
    clock=time.time,
) -> FastAPI:
    """Build the FastAPI app with explicit dependencies.

    ``delay_provider`` needs ``.load() -> DelayStore`` (and optionally ``.ping()``).
    ``query_sink`` needs ``.write_query(record: dict)``.
    """
    app = FastAPI(title="transit-router", version=__version__)
    # Same-origin in production (the page is served from "/"), but permissive CORS
    # lets the page also be opened directly during development.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.state.graph = graph
    app.state.feed = feed
    app.state.delay_provider = delay_provider
    app.state.query_sink = query_sink or NullQuerySink()
    app.state.max_speed = (
        max_speed if max_speed is not None else compute_max_speed(graph, feed)
    )
    app.state.clock = clock
    # Cache active-trip sets per service date (same for all queries on a date).
    app.state.active_trips_cache = {}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(_load_index_html())

    @app.get("/stops", response_model=StopsResponse)
    def stops(request: Request) -> StopsResponse:
        feed = request.app.state.feed
        items = [
            StopModel(id=s.stop_id, name=s.name or s.stop_id, lat=s.lat, lon=s.lon)
            for s in feed.stops.values()
            if s.lat is not None and s.lon is not None
        ]
        return StopsResponse(count=len(items), stops=items)

    @app.get("/health", response_model=HealthResponse)
    def health(request: Request) -> HealthResponse:
        st = request.app.state
        provider = st.delay_provider
        realtime_ok = bool(provider) and (not hasattr(provider, "ping") or provider.ping())
        return HealthResponse(
            status="ok",
            version=__version__,
            graph_nodes=len(st.graph.nodes),
            graph_edges=st.graph.edge_count(),
            realtime_available=realtime_ok,
        )

    @app.post("/route", response_model=RouteResponse)
    def route(req: RouteRequest, background: BackgroundTasks, request: Request) -> RouteResponse:
        st = request.app.state
        graph, feed = st.graph, st.feed
        started = time.perf_counter()

        # Parse + validate inputs (return a 200 with found=False on bad data is
        # avoided; we use HTTP 4xx for client errors).
        from fastapi import HTTPException

        import datetime

        try:
            departure = parse_gtfs_time(_normalize_time(req.departure_time))
        except GTFSError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if departure is None:
            raise HTTPException(status_code=400, detail="departure_time is required")
        try:
            service_date = datetime.date.fromisoformat(req.date)
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
        for label, stop_id in (("origin", req.origin), ("destination", req.destination)):
            if stop_id not in feed.stops:
                raise HTTPException(status_code=404, detail=f"{label} stop {stop_id!r} not found")
        if req.algorithm not in ("dijkstra", "astar"):
            raise HTTPException(status_code=400, detail="algorithm must be dijkstra or astar")

        # Service-date awareness: only trips running on `date` are routable.
        cache = st.active_trips_cache
        active_trips = cache.get(req.date)
        if active_trips is None:
            active_trips = feed.active_trip_ids(service_date)
            cache[req.date] = active_trips

        # Load current delays from Redis (one round trip), degrading gracefully.
        delays = None
        if req.use_realtime and st.delay_provider is not None:
            try:
                delays = st.delay_provider.load()
            except Exception:
                delays = None  # Redis unavailable -> fall back to schedule

        if req.algorithm == "astar":
            journey = earliest_arrival_astar(
                graph, feed, req.origin, req.destination, departure,
                max_speed=st.max_speed, delays=delays, active_trips=active_trips,
            )
        else:
            journey = earliest_arrival(
                graph, req.origin, req.destination, departure,
                delays=delays, active_trips=active_trips,
            )

        latency_ms = (time.perf_counter() - started) * 1000.0
        used_realtime = delays is not None
        delayed_trips = len(delays.delayed_trips()) if delays is not None else 0

        # Record the query to BigQuery off the response path.
        record = build_query_record(
            origin=req.origin,
            destination=req.destination,
            service_date=req.date,
            departure_seconds=departure,
            algorithm=req.algorithm,
            used_realtime=used_realtime,
            found=journey is not None,
            arrival_seconds=journey.arrival_time if journey else None,
            total_seconds=journey.total_time if journey else None,
            num_legs=len(journey.legs) if journey else 0,
            latency_ms=latency_ms,
            query_epoch=st.clock(),
        )
        background.add_task(st.query_sink.write_query, record)

        if journey is None:
            return RouteResponse(
                found=False,
                origin=req.origin,
                destination=req.destination,
                service_date=req.date,
                requested_departure=format_seconds(departure),
                used_realtime=used_realtime,
                delayed_trips=delayed_trips,
                latency_ms=latency_ms,
            )

        return RouteResponse(
            found=True,
            origin=req.origin,
            destination=req.destination,
            service_date=req.date,
            requested_departure=format_seconds(departure),
            arrival_time=format_seconds(journey.arrival_time),
            arrival_seconds=journey.arrival_time,
            total_seconds=journey.total_time,
            used_realtime=used_realtime,
            delayed_trips=delayed_trips,
            legs=_legs_to_models(feed, journey),
            latency_ms=latency_ms,
        )

    return app


def create_production_app() -> FastAPI:  # pragma: no cover - wires live GCP deps
    """uvicorn entry point: read Settings, load the feed, wire GCP backends."""
    from transit_router.gcp.config import Settings
    from transit_router.gcp.redis_store import RedisDelayProvider, connect_redis

    settings = Settings.from_env()
    feed = load_feed(settings.static_feed)
    graph = TimeExpandedGraph.build(feed)

    delay_provider = None
    if settings.redis_host:
        client = connect_redis(settings.redis_host, settings.redis_port)
        delay_provider = RedisDelayProvider(client, settings.redis_delays_key)

    query_sink = None
    if settings.project_id:
        from transit_router.gcp.bigquery_sink import BigQuerySink

        query_sink = BigQuerySink(
            settings.project_id,
            settings.bq_dataset,
            settings.bq_snapshots_table,
            settings.bq_queries_table,
        )

    return create_app(graph, feed, delay_provider, query_sink)
