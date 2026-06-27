"""Command-line entry point for transit-router.

Currently exposes a single ``load`` command that parses a GTFS zip and prints
summary statistics. A FastAPI server will be added later (see README roadmap).
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

from transit_router.benchmark import (
    build_grid_feed,
    format_benchmark_table,
    run_benchmark,
)
from transit_router.graph import GraphConfig, TimeExpandedGraph
from transit_router.gtfs import GTFSError, load_feed, parse_gtfs_time
from transit_router.realtime import poll_once
from transit_router.router import (
    earliest_arrival,
    earliest_arrival_astar,
    format_journey,
    format_seconds,
)


def _cmd_load(path: str) -> int:
    try:
        feed = load_feed(path)
    except GTFSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    summary = feed.summary()
    print(f"Loaded GTFS feed: {path}")
    print(f"  Stops:             {summary['stops']:>10,}")
    print(f"  Routes:            {summary['routes']:>10,}")
    print(f"  Trips:             {summary['trips']:>10,}")
    print(f"  Stop-time events:  {summary['stop_time_events']:>10,}")
    print(f"  Services:          {summary['services']:>10,}")
    return 0


def _cmd_graph(path: str, transfer_radius: float) -> int:
    try:
        feed = load_feed(path)
    except GTFSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    config = GraphConfig(max_transfer_distance_m=transfer_radius)
    graph = TimeExpandedGraph.build(feed, config)
    size = graph.graph_size()
    by_kind = size["edges_by_kind"]

    print(f"Built time-expanded graph from: {path}")
    print(f"  Nodes:             {size['nodes']:>12,}")
    print(f"  Edges:             {size['edges']:>12,}")
    print(f"    trip:            {by_kind['trip']:>12,}")
    print(f"    wait:            {by_kind['wait']:>12,}")
    print(f"    transfer:        {by_kind['transfer']:>12,}  (<= {transfer_radius:.0f} m)")
    print(f"  Memory (approx.):  {size['memory_human']:>12}")
    return 0


def _normalize_time(value: str) -> str:
    """Accept ``HH:MM`` or ``HH:MM:SS`` (hours may exceed 24)."""
    parts = value.split(":")
    if len(parts) == 2:
        return value + ":00"
    return value


def _route(graph, feed, origin, destination, departure, use_astar, delays=None, active_trips=None):
    if use_astar:
        return earliest_arrival_astar(
            graph, feed, origin, destination, departure, delays=delays, active_trips=active_trips
        )
    return earliest_arrival(
        graph, origin, destination, departure, delays=delays, active_trips=active_trips
    )


def _cmd_route(
    path: str,
    origin: str,
    destination: str,
    date_str: str,
    time_str: str,
    use_astar: bool,
    realtime: Optional[str],
) -> int:
    import datetime

    try:
        feed = load_feed(path)
    except GTFSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        departure = parse_gtfs_time(_normalize_time(time_str))
    except GTFSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if departure is None:
        print("error: a departure time is required", file=sys.stderr)
        return 1
    try:
        service_date = datetime.date.fromisoformat(date_str)
    except ValueError:
        print(f"error: date must be YYYY-MM-DD, got {date_str!r}", file=sys.stderr)
        return 1

    for label, stop_id in (("origin", origin), ("destination", destination)):
        if stop_id not in feed.stops:
            print(f"error: {label} stop {stop_id!r} not found in feed", file=sys.stderr)
            return 1

    active_trips = feed.active_trip_ids(service_date)
    if not active_trips:
        print(
            f"warning: no trips run on {date_str} ({service_date:%A}); "
            f"check the feed's calendar.",
            file=sys.stderr,
        )

    graph = TimeExpandedGraph.build(feed)

    scheduled = _route(graph, feed, origin, destination, departure, use_astar,
                       active_trips=active_trips)

    if realtime is None:
        if scheduled is None:
            print(
                f"No journey found from {origin} to {destination} "
                f"departing at or after {time_str}.",
                file=sys.stderr,
            )
            return 2
        print(format_journey(scheduled, feed))
        return 0

    # Realtime mode: show the scheduled plan, then how live delays shift it.
    delays, _message = poll_once(realtime, feed)
    live = _route(graph, feed, origin, destination, departure, use_astar,
                  delays=delays, active_trips=active_trips)

    print(f"Live delays loaded: {len(delays.delayed_trips())} trip(s) delayed, "
          f"{len(delays)} stop update(s)")
    print()
    print("=== SCHEDULED ===")
    print(format_journey(scheduled, feed) if scheduled else "  (no scheduled journey)")
    print()
    print("=== WITH LIVE DELAYS ===")
    print(format_journey(live, feed) if live else "  (no journey under current delays)")

    if scheduled and live:
        shift = live.arrival_time - scheduled.arrival_time
        print()
        if shift == 0:
            print("Arrival unchanged by current delays.")
        else:
            print(
                f"Arrival shifts {format_seconds(scheduled.arrival_time)} -> "
                f"{format_seconds(live.arrival_time)} "
                f"({'+' if shift > 0 else ''}{shift // 60} min)"
            )
    return 0


def _cmd_poll(source: str, feed_path: Optional[str]) -> int:
    static_feed = None
    if feed_path:
        try:
            static_feed = load_feed(feed_path)
        except GTFSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    try:
        delays, message = poll_once(source, static_feed)
    except Exception as exc:  # network / parse errors
        print(f"error: failed to poll realtime feed: {exc}", file=sys.stderr)
        return 1

    trip_updates = sum(1 for e in message.entity if e.HasField("trip_update"))
    print(f"Polled TripUpdates from: {source}")
    print(f"  Feed entities:        {len(message.entity):>8,}")
    print(f"  Trip updates:         {trip_updates:>8,}")
    print(f"  Trips with delays:    {len(delays.delayed_trips()):>8,}")
    print(f"  (trip, stop) delays:  {len(delays):>8,}")
    return 0


def _cmd_bench(path: Optional[str], grid: int, queries: int, seed: int) -> int:
    if path:
        try:
            feed = load_feed(path)
        except GTFSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        label = f"provided GTFS feed ({path})"
    else:
        feed = build_grid_feed(grid=grid)
        label = f"synthetic grid {grid}x{grid}, {len(feed.trips):,} trips"

    result = run_benchmark(feed, n_queries=queries, seed=seed, grid_label=label)
    print(format_benchmark_table(result))
    return 0 if result.identical == result.n_queries else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="transit-router",
        description="A transit routing engine built on GTFS static feeds.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    load_parser = subparsers.add_parser(
        "load",
        help="Load a GTFS static feed (zip) and print summary statistics.",
    )
    load_parser.add_argument(
        "path",
        help="Path to the GTFS static feed zip file.",
    )

    graph_parser = subparsers.add_parser(
        "graph",
        help="Build the time-expanded graph from a feed and report its size.",
    )
    graph_parser.add_argument(
        "path",
        help="Path to the GTFS static feed zip file.",
    )
    graph_parser.add_argument(
        "--transfer-radius",
        type=float,
        default=200.0,
        metavar="METERS",
        help="Max walking distance for transfer edges (default: 200).",
    )

    route_parser = subparsers.add_parser(
        "route",
        help="Find the earliest-arrival journey between two stops.",
    )
    route_parser.add_argument("origin", help="Origin stop_id.")
    route_parser.add_argument("destination", help="Destination stop_id.")
    route_parser.add_argument(
        "time",
        help="Departure time as HH:MM or HH:MM:SS (hours may exceed 24).",
    )
    route_parser.add_argument(
        "path",
        help="Path to the GTFS static feed zip file.",
    )
    route_parser.add_argument(
        "--date",
        required=True,
        metavar="YYYY-MM-DD",
        help="Service date — only trips running that day are used.",
    )
    route_parser.add_argument(
        "--astar",
        action="store_true",
        help="Use A* with the geographic heuristic instead of plain Dijkstra.",
    )
    route_parser.add_argument(
        "--realtime",
        default=None,
        metavar="URL_OR_FILE",
        help="GTFS-Realtime TripUpdates source; shows scheduled vs delayed itinerary.",
    )

    poll_parser = subparsers.add_parser(
        "poll",
        help="Fetch a GTFS-Realtime TripUpdates feed once and report delay counts.",
    )
    poll_parser.add_argument(
        "source",
        help="GTFS-Realtime TripUpdates URL or local .pb file path.",
    )
    poll_parser.add_argument(
        "--feed",
        default=None,
        metavar="PATH",
        help="Static GTFS zip, used to propagate delays along each trip's stops.",
    )

    bench_parser = subparsers.add_parser(
        "bench",
        help="Benchmark Dijkstra vs A* on random queries and print a table.",
    )
    bench_parser.add_argument(
        "--feed",
        default=None,
        metavar="PATH",
        help="GTFS zip to benchmark on (default: a synthetic grid network).",
    )
    bench_parser.add_argument(
        "--grid", type=int, default=8, help="Grid size for the synthetic feed (default: 8)."
    )
    bench_parser.add_argument(
        "--queries", type=int, default=300, help="Number of random queries (default: 300)."
    )
    bench_parser.add_argument(
        "--seed", type=int, default=1234, help="RNG seed for reproducibility (default: 1234)."
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "load":
        return _cmd_load(args.path)
    if args.command == "graph":
        return _cmd_graph(args.path, args.transfer_radius)
    if args.command == "route":
        return _cmd_route(
            args.path, args.origin, args.destination, args.date, args.time,
            args.astar, args.realtime,
        )
    if args.command == "poll":
        return _cmd_poll(args.source, args.feed)
    if args.command == "bench":
        return _cmd_bench(args.feed, args.grid, args.queries, args.seed)

    parser.error(f"unknown command: {args.command}")
    return 2  # unreachable; parser.error exits


if __name__ == "__main__":
    raise SystemExit(main())
