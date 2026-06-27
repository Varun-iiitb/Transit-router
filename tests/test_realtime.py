"""Tests for GTFS-Realtime delay ingestion and delay-aware routing."""

import pytest

from transit_router.graph import TimeExpandedGraph
from transit_router.gtfs import load_feed
from transit_router.realtime import (
    DelayStore,
    build_trip_updates,
    extract_delays,
    parse_feed,
    poll_once,
)
from transit_router.router import earliest_arrival, earliest_arrival_astar

from sample_feed import make_delay_feed_zip, make_sample_feed_zip


def H(h, m=0, s=0):
    return h * 3600 + m * 60 + s


# ---------------------------------------------------------------- DelayStore
def test_delay_store_basics():
    store = DelayStore()
    assert store.get("T1", "S1") == 0  # unknown -> on time
    assert not store
    store.set("T1", "S3", 600)
    assert store.get("T1", "S3") == 600
    assert len(store) == 1
    assert store.delayed_trips() == {"T1"}
    assert bool(store)


# ------------------------------------------------------------- parse + extract
def test_build_parse_roundtrip():
    data = build_trip_updates([("T1", [("S3", 600)])])
    message = parse_feed(data)
    assert len(message.entity) == 1
    assert message.entity[0].trip_update.trip.trip_id == "T1"


def test_extract_delays_without_feed_lists_explicit_stops():
    message = parse_feed(build_trip_updates([("T1", [("S2", 120), ("S3", 300)])]))
    rows = set(extract_delays(message))
    assert rows == {("T1", "S2", 120), ("T1", "S3", 300)}


def test_extract_delays_propagates_along_trip(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    # Only S2 is updated; the delay must carry forward to S3 (later in T1).
    message = parse_feed(build_trip_updates([("T1", [("S2", 300)])]))
    rows = dict(((t, s), d) for t, s, d in extract_delays(message, feed))
    assert rows[("T1", "S2")] == 300
    assert rows[("T1", "S3")] == 300  # propagated
    assert ("T1", "S1") not in rows  # before the first update -> untouched


def test_ingest_builds_store(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    message = parse_feed(build_trip_updates([("T1", [("S2", 300)])]))
    store = DelayStore().ingest(message, feed)
    assert store.get("T1", "S3") == 300
    assert store.delayed_trips() == {"T1"}


def test_poll_once_from_file(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    pb = tmp_path / "trip_updates.pb"
    pb.write_bytes(build_trip_updates([("T1", [("S2", 300)])]))
    store, message = poll_once(str(pb), feed)
    assert store.get("T1", "S3") == 300
    assert len(message.entity) == 1


# --------------------------------------------------------- delay-aware routing
def test_delay_shifts_arrival(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    graph = TimeExpandedGraph.build(feed)

    scheduled = earliest_arrival(graph, "S1", "S3", H(8))
    assert scheduled.arrival_time == H(8, 30)

    # Whole T1 trip running 10 minutes late.
    store = DelayStore()
    for stop in ("S1", "S2", "S3"):
        store.set("T1", stop, 600)

    live = earliest_arrival(graph, "S1", "S3", H(8), delays=store)
    assert live.arrival_time == H(8, 40)  # shifted by the delay
    # The single ride leg now boards and alights 10 minutes later.
    ride = next(leg for leg in live.legs if leg.kind == "ride")
    assert ride.dep_time == H(8, 10)
    assert ride.arr_time == H(8, 40)


def test_zero_delay_store_matches_scheduled(tmp_path):
    feed = load_feed(make_sample_feed_zip(tmp_path))
    graph = TimeExpandedGraph.build(feed)
    empty = DelayStore()  # no entries -> everything on time
    assert (
        earliest_arrival(graph, "S1", "S3", H(8), delays=empty).arrival_time
        == earliest_arrival(graph, "S1", "S3", H(8)).arrival_time
    )


def test_delay_causes_missed_connection(tmp_path):
    feed = load_feed(make_delay_feed_zip(tmp_path))
    graph = TimeExpandedGraph.build(feed)

    # Scheduled: P -> walk -> Q1 (08:05), arriving Y at 08:30.
    scheduled = earliest_arrival(graph, "X", "Y", H(7))
    assert scheduled.arrival_time == H(8, 30)
    assert [leg.trip_id for leg in scheduled.legs if leg.kind == "ride"] == ["P", "Q1"]

    # P arrives A 10 min late -> miss Q1's 08:05, fall back to Q2 (08:20 -> 08:45).
    store = DelayStore()
    store.set("P", "A", 600)
    live = earliest_arrival(graph, "X", "Y", H(7), delays=store)
    assert live.arrival_time == H(8, 45)
    assert [leg.trip_id for leg in live.legs if leg.kind == "ride"] == ["P", "Q2"]


def test_astar_matches_dijkstra_under_delays(tmp_path):
    feed = load_feed(make_delay_feed_zip(tmp_path))
    graph = TimeExpandedGraph.build(feed)
    store = DelayStore()
    store.set("P", "A", 600)

    dij = earliest_arrival(graph, "X", "Y", H(7), delays=store)
    ast = earliest_arrival_astar(graph, feed, "X", "Y", H(7), delays=store)
    assert ast.arrival_time == dij.arrival_time == H(8, 45)
    assert [l.trip_id for l in ast.legs if l.kind == "ride"] == ["P", "Q2"]
