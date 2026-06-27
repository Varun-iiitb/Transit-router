"""Time-expanded graph built from a loaded GTFS :class:`Feed`.

Node model
----------
A node is a single time-stamped event at a stop: a ``(stop_id, time)`` pair,
where ``time`` is seconds-since-midnight (so after-midnight "owl" events keep
times >= 86400 and stay correctly ordered). Simultaneous events at the same stop
collapse to one node, which keeps the graph compact.

Edges (all directed, all weights are durations in seconds)
----------------------------------------------------------
* **trip**     — consecutive events on the same trip: riding between stops, and
                 dwelling at a stop. Weight = travel/dwell time.
* **wait**     — at one stop, each event to the next-later event. Lets a traveler
                 stay put and catch a later departure. Weight = wait time.
* **transfer** — an arrival event to the earliest *boardable* departure at a stop
                 within walking range (haversine <= ``max_transfer_distance_m``).
                 Weight = elapsed time (walk + any residual wait).

The key invariant
-----------------
For **every** edge ``u -> v``, ``weight == time(v) - time(u) >= 0``. Therefore the
length of *any* path equals the wall-clock time elapsed between its endpoints, and
a shortest path from a departure node to any node at the destination stop is the
*earliest arrival* journey. All time-dependence lives in which edges exist, not in
the search algorithm. See the README for the full argument.
"""

from __future__ import annotations

import sys
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from math import asin, ceil, cos, radians, sin, sqrt
from typing import Iterable, NamedTuple, Optional

from transit_router.models import Feed

EARTH_RADIUS_M = 6_371_000.0

# Edge kinds (module-level constants so all Edge tuples share the same str object).
TRIP = "trip"
WAIT = "wait"
TRANSFER = "transfer"


class GraphError(Exception):
    """Raised when the feed cannot be turned into a consistent graph."""


class Node(NamedTuple):
    """An event: being at ``stop_id`` at ``time`` (seconds since midnight)."""

    stop_id: str
    time: int


class Edge(NamedTuple):
    """A directed, weighted connection to node index ``to``.

    ``trip`` carries the originating ``trip_id`` for ``TRIP`` edges (used to
    label "board trip X" during itinerary reconstruction); it is ``None`` for
    ``WAIT`` and ``TRANSFER`` edges.
    """

    to: int
    weight: int
    kind: str
    trip: Optional[str] = None


@dataclass(slots=True)
class GraphConfig:
    """Tunables for transfer-edge construction."""

    max_transfer_distance_m: float = 200.0
    walking_speed_mps: float = 1.4  # ~5 km/h
    min_transfer_seconds: int = 0
    # Same-stop boarding is already modeled losslessly by waiting edges (you wait
    # in place, then take a departure's trip edge), so same-stop transfer edges
    # are redundant by default. Enable to add them (e.g. to study the overhead,
    # or alongside a positive min_transfer_seconds buffer).
    include_same_stop_transfers: bool = False


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two lat/lon points, in meters."""
    rlat1, rlat2 = radians(lat1), radians(lat2)
    dlat = radians(lat2 - lat1)
    dlon = radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(rlat1) * cos(rlat2) * sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_M * asin(sqrt(a))


def _human_bytes(num: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(num) < 1024.0:
            return f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} TiB"


class TimeExpandedGraph:
    """A time-expanded graph stored as adjacency lists.

    Use :meth:`build` to construct one from a :class:`Feed`.
    """

    def __init__(
        self,
        nodes: list[Node],
        adjacency: list[list[Edge]],
        index: dict[tuple[str, int], int],
        config: GraphConfig,
        stop_nodes: dict[str, list[int]],
        transfer_walk_time: dict[tuple[int, int], int],
    ) -> None:
        self.nodes = nodes
        self.adjacency = adjacency
        self.index = index
        self.config = config
        # stop_id -> node indices at that stop, sorted by time (ascending).
        self.stop_nodes = stop_nodes
        self._stop_node_times = {
            stop_id: [nodes[i].time for i in idxs] for stop_id, idxs in stop_nodes.items()
        }
        # (from_node, to_node) -> walking time in seconds, for transfer edges only.
        # Kept so the router can recompute transfer timing under live delays
        # (the edge's scheduled weight bundles walk + residual wait, which the
        # walk time lets us separate).
        self.transfer_walk_time = transfer_walk_time

    # ------------------------------------------------------------------ build
    @classmethod
    def build(cls, feed: Feed, config: Optional[GraphConfig] = None) -> "TimeExpandedGraph":
        config = config or GraphConfig()

        nodes: list[Node] = []
        adjacency: list[list[Edge]] = []
        index: dict[tuple[str, int], int] = {}
        arrival_idx: set[int] = set()
        departure_idx: set[int] = set()

        def get_node(stop_id: str, time: int) -> int:
            key = (stop_id, time)
            i = index.get(key)
            if i is None:
                i = len(nodes)
                index[key] = i
                # Intern stop_id so the many nodes at one stop share one string.
                nodes.append(Node(sys.intern(stop_id), time))
                adjacency.append([])
            return i

        cls._build_trip_edges(feed, get_node, nodes, adjacency, arrival_idx, departure_idx)
        by_stop = cls._build_wait_edges(nodes, adjacency)
        transfer_walk_time: dict[tuple[int, int], int] = {}
        cls._build_transfer_edges(
            feed, config, nodes, adjacency, by_stop, arrival_idx, departure_idx, transfer_walk_time
        )

        return cls(nodes, adjacency, index, config, by_stop, transfer_walk_time)

    @staticmethod
    def _build_trip_edges(feed, get_node, nodes, adjacency, arrival_idx, departure_idx) -> None:
        """Chain each trip's events (arrival then departure, stop by stop)."""
        by_trip: dict[str, list] = defaultdict(list)
        for st in feed.stop_times:
            by_trip[st.trip_id].append(st)

        for trip_id, stop_times in by_trip.items():
            trip_id = sys.intern(trip_id)
            stop_times.sort(key=lambda s: s.stop_sequence)
            sequence: list[int] = []
            for st in stop_times:
                if st.arrival_time is not None:
                    ai = get_node(st.stop_id, st.arrival_time)
                    arrival_idx.add(ai)
                    sequence.append(ai)
                if st.departure_time is not None:
                    di = get_node(st.stop_id, st.departure_time)
                    departure_idx.add(di)
                    sequence.append(di)

            for a, b in zip(sequence, sequence[1:]):
                if a == b:  # arrival and departure merged (zero dwell) -> no self-loop
                    continue
                weight = nodes[b].time - nodes[a].time
                if weight < 0:
                    raise GraphError(
                        f"Non-monotonic times on trip {trip_id!r} at stop "
                        f"{nodes[b].stop_id!r}: {nodes[a].time} -> {nodes[b].time}"
                    )
                adjacency[a].append(Edge(b, weight, TRIP, trip_id))

    @staticmethod
    def _build_wait_edges(nodes, adjacency) -> dict[str, list[int]]:
        """Chain all events at each stop in time order. Returns stop -> node idxs."""
        by_stop: dict[str, list[int]] = defaultdict(list)
        for i, node in enumerate(nodes):
            by_stop[node.stop_id].append(i)

        for idxs in by_stop.values():
            idxs.sort(key=lambda i: nodes[i].time)
            for a, b in zip(idxs, idxs[1:]):
                weight = nodes[b].time - nodes[a].time
                adjacency[a].append(Edge(b, weight, WAIT))
        return by_stop

    @staticmethod
    def _build_transfer_edges(
        feed, config, nodes, adjacency, by_stop, arrival_idx, departure_idx, walk_times
    ) -> None:
        """Walk from each arrival to the earliest boardable departure nearby.

        We connect to only the *earliest* feasible departure at each neighbor
        stop; the destination stop's waiting chain reaches every later departure
        from there, so one edge per (arrival, neighbor) keeps the graph small
        without losing any journey.
        """
        # Per-stop sorted departure nodes, for fast "earliest after threshold".
        dep_idx_by_stop: dict[str, list[int]] = {}
        dep_times_by_stop: dict[str, list[int]] = {}
        for stop_id, idxs in by_stop.items():
            deps = sorted((i for i in idxs if i in departure_idx), key=lambda i: nodes[i].time)
            if deps:
                dep_idx_by_stop[stop_id] = deps
                dep_times_by_stop[stop_id] = [nodes[i].time for i in deps]

        # Stops that both appear in the graph and have coordinates.
        coords: dict[str, tuple[float, float]] = {}
        for stop_id in by_stop:
            stop = feed.stops.get(stop_id)
            if stop and stop.lat is not None and stop.lon is not None:
                coords[stop_id] = (stop.lat, stop.lon)

        radius = config.max_transfer_distance_m
        speed = config.walking_speed_mps
        min_transfer = config.min_transfer_seconds
        same_stop = config.include_same_stop_transfers

        # Precompute reachable neighbor stops (and walk distance) for each stop.
        coord_stops = list(coords)
        neighbors: dict[str, list[tuple[str, float]]] = defaultdict(list)
        for s1 in coord_stops:
            lat1, lon1 = coords[s1]
            for s2 in coord_stops:
                if s2 == s1 and not same_stop:
                    continue
                lat2, lon2 = coords[s2]
                dist = haversine_m(lat1, lon1, lat2, lon2)
                if dist <= radius:
                    neighbors[s1].append((s2, dist))

        for a in sorted(arrival_idx):  # sorted for deterministic edge ordering
            stop_id = nodes[a].stop_id
            nearby = neighbors.get(stop_id)
            if not nearby:
                continue
            t = nodes[a].time
            for s2, dist in nearby:
                dep_times = dep_times_by_stop.get(s2)
                if not dep_times:
                    continue
                transfer_time = max(min_transfer, ceil(dist / speed))
                threshold = t + transfer_time
                pos = bisect_left(dep_times, threshold)
                if pos >= len(dep_times):
                    continue
                b = dep_idx_by_stop[s2][pos]
                if b == a:
                    # The earliest feasible departure is this very node (same-stop,
                    # simultaneous): its own trip edges already board it. Skip ahead.
                    pos += 1
                    if pos >= len(dep_times):
                        continue
                    b = dep_idx_by_stop[s2][pos]
                weight = nodes[b].time - t
                adjacency[a].append(Edge(b, weight, TRANSFER))
                walk_times[(a, b)] = transfer_time

    # ----------------------------------------------------------------- queries
    def node_index(self, stop_id: str, time: int) -> Optional[int]:
        """Return the node index for an event, or ``None`` if it doesn't exist."""
        return self.index.get((stop_id, time))

    def earliest_node_at_or_after(self, stop_id: str, time: int) -> Optional[int]:
        """Return the earliest event node at ``stop_id`` with ``time >= time``.

        This is the starting node for a journey: a traveler present at the stop
        at ``time`` can reach this event and, via the stop's waiting chain, every
        later event there. Returns ``None`` if the stop is unknown or has no
        event at or after ``time``.
        """
        times = self._stop_node_times.get(stop_id)
        if not times:
            return None
        pos = bisect_left(times, time)
        if pos >= len(times):
            return None
        return self.stop_nodes[stop_id][pos]

    def neighbors(self, node: int) -> list[Edge]:
        """Out-edges from a node."""
        return self.adjacency[node]

    def edges(self) -> Iterable[tuple[int, Edge]]:
        """Yield ``(from_index, edge)`` for every edge in the graph."""
        for i, adj in enumerate(self.adjacency):
            for edge in adj:
                yield i, edge

    def edge_count(self) -> int:
        return sum(len(adj) for adj in self.adjacency)

    def edges_by_kind(self) -> dict[str, int]:
        counts = {TRIP: 0, WAIT: 0, TRANSFER: 0}
        for adj in self.adjacency:
            for edge in adj:
                counts[edge.kind] += 1
        return counts

    def graph_size(self) -> dict[str, object]:
        """Report node/edge counts and an approximate in-memory footprint."""
        node_count = len(self.nodes)
        edge_count = self.edge_count()
        memory = self._estimate_memory_bytes()
        return {
            "nodes": node_count,
            "edges": edge_count,
            "edges_by_kind": self.edges_by_kind(),
            "memory_bytes": memory,
            "memory_human": _human_bytes(memory),
        }

    def _estimate_memory_bytes(self) -> int:
        """Approximate retained bytes of the adjacency-list representation.

        Counts the node list, adjacency lists, edge tuples and the index dict.
        Interned stop_id strings are counted once. This is an estimate (it ignores
        shared small-int caching and interpreter overhead), but it tracks the real
        cost well enough to compare feeds and representations.
        """
        total = sys.getsizeof(self.nodes)
        total += sys.getsizeof(self.adjacency)
        total += sys.getsizeof(self.index)

        seen_strings: set[int] = set()
        for node in self.nodes:
            total += sys.getsizeof(node)
            sid = node.stop_id
            if id(sid) not in seen_strings:
                seen_strings.add(id(sid))
                total += sys.getsizeof(sid)

        for adj in self.adjacency:
            total += sys.getsizeof(adj)
            for edge in adj:
                total += sys.getsizeof(edge)

        for key in self.index:
            total += sys.getsizeof(key)

        total += sys.getsizeof(self.transfer_walk_time)
        for key in self.transfer_walk_time:
            total += sys.getsizeof(key)

        return total
