"""Earliest-arrival journey planning over the time-expanded graph.

The core is a textbook best-first search with a binary heap. With a zero
heuristic it is plain Dijkstra; with the geographic heuristic
(:class:`GeoHeuristic`) it is A\\*. What makes either compute *time-dependent*
journeys is purely the graph: every edge weight equals the time elapsed across
it, so a node's shortest-path distance equals the wall-clock time you arrive
there, and the first destination node the search settles is the earliest
arrival. See the README for the full argument.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from transit_router.graph import (
    TRANSFER,
    TRIP,
    WAIT,
    Edge,
    TimeExpandedGraph,
    haversine_m,
)
from transit_router.models import Feed

if TYPE_CHECKING:
    from transit_router.realtime import DelayStore

# A heuristic maps a node index to an admissible lower bound (in seconds) on the
# remaining time to the destination. Dijkstra uses the zero heuristic.
Heuristic = Callable[[int], float]


@dataclass(slots=True)
class Leg:
    """One segment of a journey.

    ``kind`` is ``"ride"`` (aboard a vehicle), ``"transfer"`` (a walk between
    nearby stops) or ``"wait"`` (staying put for a later departure). ``trip_id``
    is set only for ride legs.
    """

    kind: str
    from_stop: str
    to_stop: str
    dep_time: int
    arr_time: int
    trip_id: Optional[str] = None

    @property
    def duration(self) -> int:
        return self.arr_time - self.dep_time


@dataclass(slots=True)
class Journey:
    """A planned journey from origin to destination."""

    origin: str
    destination: str
    requested_departure: int
    arrival_time: int
    legs: list[Leg]

    @property
    def board_time(self) -> int:
        """When the traveler actually first moves (first ride/transfer)."""
        for leg in self.legs:
            if leg.kind != WAIT:
                return leg.dep_time
        return self.requested_departure

    @property
    def total_time(self) -> int:
        """Elapsed time from the requested departure to arrival."""
        return self.arrival_time - self.requested_departure


_INF = float("inf")


@dataclass(slots=True)
class PlanResult:
    """A planned journey plus the search statistics that produced it."""

    journey: Optional[Journey]
    nodes_expanded: int


def _zero_heuristic(node: int) -> float:
    return 0.0


def _effective_arrival(
    graph: TimeExpandedGraph,
    delays: Optional["DelayStore"],
    u: int,
    edge: Edge,
    g_u: int,
) -> Optional[int]:
    """Effective arrival time at ``edge.to`` if you are at ``u`` at clock time ``g_u``.

    This is the delay-aware edge "weight" — it returns the actual time you reach
    the next node, or ``None`` if the move is infeasible (you missed the vehicle).
    Each edge kind handles delays differently:

    * **trip**  — the vehicle departs ``u``'s stop at ``scheduled + delay(trip,stop)``
      and reaches ``v``'s stop at ``scheduled + delay(trip,stop)``. You must be at
      ``u`` by the effective departure (else the bus is gone); the arrival is the
      effective scheduled arrival. Trip edges carry their ``trip_id``, so the delay
      lookup is unambiguous even though nodes are shared across trips.
    * **wait**  — staying at a stop. You reach the next event at ``max(g_u, sched)``:
      waiting absorbs lateness up to the next scheduled event, and carries it past
      otherwise.
    * **transfer** — walk the fixed walking time, then you're at the destination
      stop; reach the landing event at ``max(sched, g_u + walk)``. Whether you can
      actually board there is decided by the *next* (trip) edge's feasibility.

    With ``delays is None`` (or all-zero) this reduces exactly to the scheduled
    case (``g`` stays equal to each node's scheduled time), so plain Dijkstra/A\\*
    behavior is unchanged.
    """
    nodes = graph.nodes
    v = edge.to

    if edge.kind == TRIP:
        if delays is None:
            eff_from = nodes[u].time
            eff_to = nodes[v].time
        else:
            eff_from = nodes[u].time + delays.get(edge.trip, nodes[u].stop_id)
            eff_to = nodes[v].time + delays.get(edge.trip, nodes[v].stop_id)
        if g_u > eff_from:
            return None  # the (possibly delayed) vehicle has already left
        # Clamp so a path can never arrive before it departs (guards against
        # inconsistent realtime data where delay drops faster than travel time).
        return eff_to if eff_to >= g_u else g_u

    if edge.kind == WAIT:
        sched_to = nodes[v].time
        return g_u if g_u > sched_to else sched_to

    # TRANSFER
    sched_to = nodes[v].time
    walk = graph.transfer_walk_time.get((u, v), edge.weight)
    landing = g_u + walk
    return landing if landing > sched_to else sched_to


def plan(
    graph: TimeExpandedGraph,
    origin: str,
    destination: str,
    departure_time: int,
    heuristic: Optional[Heuristic] = None,
    delays: Optional["DelayStore"] = None,
    active_trips: Optional[set[str]] = None,
) -> PlanResult:
    """Plan a journey and report how many nodes the search expanded.

    With ``heuristic=None`` this is Dijkstra; pass a :class:`GeoHeuristic` for
    A\\*. With ``delays`` set, edge weights reflect live delays (see
    :func:`_effective_arrival`). With ``active_trips`` set, the search only boards
    trips in that set — the mechanism for **service-date awareness** (pass
    ``feed.active_trip_ids(date)``). ``active_trips=None`` means no filtering.
    ``nodes_expanded`` is the apples-to-apples work metric for comparing planners.
    """
    if origin == destination:
        trivial = Journey(origin, destination, departure_time, departure_time, [])
        return PlanResult(trivial, 0)

    source = graph.earliest_node_at_or_after(origin, departure_time)
    if source is None:
        return PlanResult(None, 0)  # not in feed, or no service at/after this time

    dest_node, parent, expanded = _search(
        graph, source, destination, heuristic or _zero_heuristic, delays, active_trips
    )
    if dest_node is None:
        return PlanResult(None, expanded)

    journey = _reconstruct(
        graph, origin, destination, departure_time, (dest_node, parent), delays
    )
    return PlanResult(journey, expanded)


def earliest_arrival(
    graph: TimeExpandedGraph,
    origin: str,
    destination: str,
    departure_time: int,
    delays: Optional["DelayStore"] = None,
    active_trips: Optional[set[str]] = None,
) -> Optional[Journey]:
    """Earliest-arrival journey via Dijkstra, or ``None`` if none exists."""
    return plan(
        graph, origin, destination, departure_time, delays=delays, active_trips=active_trips
    ).journey


def earliest_arrival_astar(
    graph: TimeExpandedGraph,
    feed: Feed,
    origin: str,
    destination: str,
    departure_time: int,
    max_speed: Optional[float] = None,
    delays: Optional["DelayStore"] = None,
    active_trips: Optional[set[str]] = None,
) -> Optional[Journey]:
    """Earliest-arrival journey via A\\* with the geographic heuristic.

    Returns the *same* journey as :func:`earliest_arrival` (the heuristic is
    admissible — delays only ever add time, so a schedule-based lower bound stays
    a lower bound). ``max_speed`` (m/s) is computed from the feed if not supplied.
    """
    if max_speed is None:
        max_speed = compute_max_speed(graph, feed)
    heuristic = GeoHeuristic(graph, feed, destination, max_speed)
    return plan(
        graph, origin, destination, departure_time, heuristic, delays, active_trips
    ).journey


def _search(
    graph: TimeExpandedGraph,
    source: int,
    destination: str,
    heuristic: Heuristic,
    delays: Optional["DelayStore"],
    active_trips: Optional[set[str]] = None,
) -> tuple[Optional[int], dict[int, tuple[int, Edge]], int]:
    """Best-first search from ``source``; stop when a ``destination`` node settles.

    Returns ``(dest_node, parent, nodes_expanded)``. ``parent`` maps each settled
    node to ``(previous_node, edge_used)`` for reconstruction; ``dest_node`` is
    ``None`` if the destination is unreachable.

    The heap is keyed by ``f = g + h`` where ``g`` is the arrival time so far and
    ``h`` is the heuristic's lower bound on the remaining time. Early-stop is
    correct because with an admissible (here, consistent) heuristic the search
    settles nodes in non-decreasing ``f`` order and a node's ``g`` is final when
    popped; the first settled destination node (where ``h == 0``, so ``f == g``)
    therefore has the minimum possible arrival time. With ``h ≡ 0`` this reduces
    exactly to Dijkstra. Delays make the edge function time-dependent but keep it
    FIFO (monotonic in ``g_u``), which is what preserves label-setting correctness.
    """
    nodes = graph.nodes
    dist: dict[int, int] = {source: nodes[source].time}
    parent: dict[int, tuple[int, Edge]] = {}
    settled: set[int] = set()
    heap: list[tuple[float, int]] = [(nodes[source].time + heuristic(source), source)]
    expanded = 0

    while heap:
        _f, u = heapq.heappop(heap)
        if u in settled:
            continue  # stale heap entry (a better distance was found earlier)
        settled.add(u)
        expanded += 1

        if nodes[u].stop_id == destination:
            return u, parent, expanded

        g_u = dist[u]
        for edge in graph.neighbors(u):
            # Service-date filter: never board a trip that isn't active today.
            # (wait/transfer edges board nothing, so they are always allowed.)
            if active_trips is not None and edge.kind == TRIP and edge.trip not in active_trips:
                continue
            nd = _effective_arrival(graph, delays, u, edge, g_u)
            if nd is None:
                continue  # infeasible under current delays (missed the vehicle)
            v = edge.to
            if nd < dist.get(v, _INF):
                dist[v] = nd
                parent[v] = (u, edge)
                heapq.heappush(heap, (nd + heuristic(v), v))

    return None, parent, expanded


def compute_max_speed(graph: TimeExpandedGraph, feed: Feed) -> float:
    """Fastest vehicle speed (m/s) observed across the feed's trip segments.

    For every trip edge between two coordinate-bearing stops, speed = straight-
    line distance / travel time. The maximum bounds how fast *anything* in this
    feed moves, which is what makes the heuristic an admissible lower bound.
    Returns ``0.0`` if no usable segment exists (heuristic then falls back to 0).
    """
    coords = _stop_coords(feed)
    nodes = graph.nodes
    best = 0.0
    for src, edge in graph.edges():
        if edge.kind != TRIP or edge.weight <= 0:
            continue
        a, b = nodes[src].stop_id, nodes[edge.to].stop_id
        ca, cb = coords.get(a), coords.get(b)
        if ca is None or cb is None:
            continue
        dist = haversine_m(ca[0], ca[1], cb[0], cb[1])
        if dist > 0:
            speed = dist / edge.weight
            if speed > best:
                best = speed
    return best


def _stop_coords(feed: Feed) -> dict[str, tuple[float, float]]:
    return {
        sid: (s.lat, s.lon)
        for sid, s in feed.stops.items()
        if s.lat is not None and s.lon is not None
    }


class GeoHeuristic:
    """A\\* heuristic: straight-line time to the destination at top speed.

    ``h(node) = haversine(node.stop, destination) / max_speed`` (cached per stop,
    computed lazily). This never overestimates the true remaining time:

    * the real route is at least as long as the straight-line distance, and
    * no vehicle travels faster than ``max_speed``, and any waiting only adds time,

    so ``actual_remaining >= distance / max_speed = h``. The bound is also
    *consistent* (``h(u) <= w(u,v) + h(v)`` for every edge), so A\\* never needs to
    re-expand a settled node. If the destination or a node's stop lacks
    coordinates, ``h`` is ``0`` there — still admissible, just less informative.
    """

    __slots__ = ("_nodes", "_coords", "_dest", "_inv_speed", "_cache", "_active")

    def __init__(
        self,
        graph: TimeExpandedGraph,
        feed: Feed,
        destination: str,
        max_speed: float,
    ) -> None:
        self._nodes = graph.nodes
        self._coords = _stop_coords(feed)
        self._cache: dict[str, float] = {}
        dest = self._coords.get(destination)
        if dest is not None and max_speed > 0:
            self._dest = dest
            self._inv_speed = 1.0 / max_speed
            self._active = True
        else:
            self._dest = (0.0, 0.0)
            self._inv_speed = 0.0
            self._active = False

    def __call__(self, node: int) -> float:
        if not self._active:
            return 0.0
        stop_id = self._nodes[node].stop_id
        cached = self._cache.get(stop_id)
        if cached is not None:
            return cached
        coord = self._coords.get(stop_id)
        if coord is None:
            h = 0.0
        else:
            h = haversine_m(coord[0], coord[1], self._dest[0], self._dest[1]) * self._inv_speed
        self._cache[stop_id] = h
        return h


def _reconstruct(
    graph: TimeExpandedGraph,
    origin: str,
    destination: str,
    requested_departure: int,
    dijkstra_result: tuple[int, dict[int, tuple[int, Edge]]],
    delays: Optional["DelayStore"] = None,
) -> Journey:
    """Rebuild the journey from parent pointers and group edges into legs."""
    dest_node, parent = dijkstra_result
    nodes = graph.nodes

    # Walk parents back to the source, collecting (edge_into_node) then reverse.
    node_seq: list[int] = [dest_node]
    edge_seq: list[Edge] = []
    cur = dest_node
    while cur in parent:
        prev, edge = parent[cur]
        edge_seq.append(edge)
        node_seq.append(prev)
        cur = prev
    node_seq.reverse()
    edge_seq.reverse()

    # Replay the path forward to get the *actual* (delay-adjusted) clock time at
    # each node, so the itinerary shows real times rather than scheduled ones.
    times: list[int] = [nodes[node_seq[0]].time]
    for k, edge in enumerate(edge_seq):
        nxt = _effective_arrival(graph, delays, node_seq[k], edge, times[k])
        # nxt is never None here: this path was found feasible by the search.
        times.append(nxt if nxt is not None else times[k])

    legs = _edges_to_legs(graph, node_seq, edge_seq, times, delays)
    return Journey(origin, destination, requested_departure, times[-1], legs)


def _ride_end(edge_seq: list[Edge], i: int, n: int) -> int:
    """Index where a ride starting at ``i`` ends (you leave the vehicle).

    Extends through trip edges on the same trip, and *absorbs* intervening wait
    edges when the same trip resumes right after them. Under delays the search can
    route a stay-on-board dwell through a platform wait edge (it reaches the
    delayed departure node at a lower clock value); since a trip never revisits a
    stop, "wait then same trip" is always dwelling, so we keep the ride whole.
    """
    trip = edge_seq[i].trip
    j = i
    while j < n:
        if edge_seq[j].kind == TRIP and edge_seq[j].trip == trip:
            j += 1
        elif edge_seq[j].kind == WAIT:
            k = j
            while k < n and edge_seq[k].kind == WAIT:
                k += 1
            if k < n and edge_seq[k].kind == TRIP and edge_seq[k].trip == trip:
                j = k  # the same trip resumes -> the waits were on-board dwell
            else:
                break  # leaving this trip (transfer-by-waiting, or journey end)
        else:
            break  # a transfer edge -> leaving this trip
    return j


def _edges_to_legs(
    graph: TimeExpandedGraph,
    node_seq: list[int],
    edge_seq: list[Edge],
    times: list[int],
    delays: Optional["DelayStore"] = None,
) -> list[Leg]:
    """Collapse the edge-by-edge path into rider-facing legs.

    Consecutive ``TRIP`` edges on the same trip become one ride; consecutive
    ``WAIT`` edges at a stop become one wait; each ``TRANSFER`` edge is its own
    leg. ``times`` holds the actual (delay-adjusted) time at each node in
    ``node_seq``, so leg times reflect live delays.
    """
    nodes = graph.nodes
    legs: list[Leg] = []
    i = 0
    n = len(edge_seq)

    while i < n:
        edge = edge_seq[i]
        if edge.kind == TRIP:
            j = _ride_end(edge_seq, i, n)
            board, alight = node_seq[i], node_seq[j]
            # The board time is the vehicle's *effective* departure (you may have
            # reached the stop earlier and waited for a delayed bus).
            board_delay = delays.get(edge.trip, nodes[board].stop_id) if delays else 0
            legs.append(
                Leg(
                    "ride",
                    nodes[board].stop_id,
                    nodes[alight].stop_id,
                    nodes[board].time + board_delay,
                    times[j],
                    edge.trip,
                )
            )
            i = j
        elif edge.kind == TRANSFER:
            a, b = node_seq[i], node_seq[i + 1]
            legs.append(
                Leg("transfer", nodes[a].stop_id, nodes[b].stop_id, times[i], times[i + 1])
            )
            i += 1
        else:  # WAIT
            j = i
            while j < n and edge_seq[j].kind == WAIT:
                j += 1
            a, b = node_seq[i], node_seq[j]
            legs.append(
                Leg("wait", nodes[a].stop_id, nodes[b].stop_id, times[i], times[j])
            )
            i = j

    return legs


# ---------------------------------------------------------------- presentation
def format_seconds(seconds: int) -> str:
    """Format seconds-since-midnight as ``HH:MM:SS`` (hours may exceed 24)."""
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _stop_name(feed: Feed, stop_id: str) -> str:
    stop = feed.stops.get(stop_id)
    return stop.name if stop and stop.name else stop_id


def _route_label(feed: Feed, trip_id: Optional[str]) -> str:
    if trip_id is None:
        return ""
    trip = feed.trips.get(trip_id)
    if not trip:
        return ""
    route = feed.routes.get(trip.route_id)
    if not route:
        return trip.route_id
    name = " ".join(p for p in (route.short_name, route.long_name) if p)
    return name or route.route_id


def format_journey(journey: Journey, feed: Feed) -> str:
    """Render a journey as a readable, multi-line itinerary."""
    origin = _stop_name(feed, journey.origin)
    destination = _stop_name(feed, journey.destination)

    lines = [
        f"Itinerary: {origin} -> {destination}",
        f"  Requested departure: {format_seconds(journey.requested_departure)}",
        f"  Earliest arrival:    {format_seconds(journey.arrival_time)}",
        f"  Total time:          {journey.total_time // 60} min",
    ]

    if not journey.legs:
        lines.append("")
        lines.append("  (origin and destination are the same stop)")
        return "\n".join(lines)

    lines.append("")
    for leg in journey.legs:
        frm = _stop_name(feed, leg.from_stop)
        to = _stop_name(feed, leg.to_stop)
        if leg.kind == "ride":
            route = _route_label(feed, leg.trip_id)
            route_suffix = f" ({route})" if route else ""
            lines.append(
                f"  {format_seconds(leg.dep_time)}  Board trip {leg.trip_id}{route_suffix} "
                f"at {frm}"
            )
            lines.append(
                f"  {format_seconds(leg.arr_time)}  Alight at {to} "
                f"({leg.duration // 60} min ride)"
            )
        elif leg.kind == "transfer":
            lines.append(
                f"  {format_seconds(leg.dep_time)}  Transfer to {to} "
                f"(arrive {format_seconds(leg.arr_time)}, {max(1, leg.duration // 60)} min)"
            )
        else:  # wait
            lines.append(
                f"  {format_seconds(leg.dep_time)}  Wait at {frm} until "
                f"{format_seconds(leg.arr_time)} ({leg.duration // 60} min)"
            )

    return "\n".join(lines)
