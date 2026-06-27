"""Tests for the GCP glue: snapshot, Redis, Pub/Sub poller, subscriber, BigQuery."""

import pytest

from transit_router.gcp.bigquery_sink import build_query_record, snapshot_to_rows
from transit_router.gcp.poller import poll_once
from transit_router.gcp.pubsub import InMemoryPublisher
from transit_router.gcp.redis_store import (
    RedisDelayWriter,
    load_delays_from_redis,
    write_snapshot_to_redis,
)
from transit_router.gcp.snapshot import DelaySnapshot
from transit_router.gcp.subscriber import handle_message
from transit_router.gtfs import load_feed
from transit_router.realtime import build_trip_updates

from fakes import FakeRedis
from sample_feed import make_delay_feed_zip


# ----------------------------------------------------------------- snapshot
def test_snapshot_json_roundtrip():
    snap = DelaySnapshot("http://feed", 1_700_000_000, [("T1", "S3", 600), ("T2", "S1", -30)])
    restored = DelaySnapshot.from_json_bytes(snap.to_json_bytes())
    assert restored.feed_url == "http://feed"
    assert restored.snapshot_epoch == 1_700_000_000
    assert restored.delays == [("T1", "S3", 600), ("T2", "S1", -30)]
    assert restored.delayed_trip_count() == 2


def test_snapshot_to_delay_store():
    store = DelaySnapshot("f", 0, [("T1", "S3", 600)]).to_delay_store()
    assert store.get("T1", "S3") == 600


# -------------------------------------------------------------------- redis
def test_redis_write_then_load_roundtrip():
    redis = FakeRedis()
    snap = DelaySnapshot("f", 0, [("T1", "S3", 600), ("P", "A", 120)])
    write_snapshot_to_redis(redis, "gtfs:delays", snap, ttl_seconds=120)

    store = load_delays_from_redis(redis, "gtfs:delays")
    assert store.get("T1", "S3") == 600
    assert store.get("P", "A") == 120
    assert store.get("T1", "S1") == 0  # absent -> on time
    assert redis.expires["gtfs:delays"] == 120


def test_redis_empty_snapshot_clears_state():
    redis = FakeRedis()
    write_snapshot_to_redis(redis, "k", DelaySnapshot("f", 0, [("T1", "S3", 600)]), 120)
    assert load_delays_from_redis(redis, "k").get("T1", "S3") == 600
    # An empty snapshot means everything is back on schedule.
    write_snapshot_to_redis(redis, "k", DelaySnapshot("f", 1, []), 120)
    assert len(load_delays_from_redis(redis, "k")) == 0


# ------------------------------------------------------------------- poller
def test_poll_once_publishes_propagated_snapshot(tmp_path):
    feed = load_feed(make_delay_feed_zip(tmp_path))
    pb = tmp_path / "rt.pb"
    pb.write_bytes(build_trip_updates([("P", [("A", 600)])]))

    publisher = InMemoryPublisher()
    snapshot = poll_once(str(pb), feed, publisher, clock=lambda: 1234)

    assert len(publisher.published) == 1
    assert snapshot.snapshot_epoch == 1234
    assert ("P", "A", 600) in snapshot.delays


# --------------------------------------------------------------- subscriber
def test_handle_message_fans_out_to_redis_and_bigquery():
    redis = FakeRedis()
    redis_sink = RedisDelayWriter(redis, "gtfs:delays", 120)
    bq_calls = []

    snap = DelaySnapshot("f", 7, [("T1", "S3", 300)])
    returned = handle_message(snap.to_json_bytes(), redis_sink, bq_calls.append)

    assert returned.delays == [("T1", "S3", 300)]
    assert load_delays_from_redis(redis, "gtfs:delays").get("T1", "S3") == 300
    assert len(bq_calls) == 1 and bq_calls[0].delays == [("T1", "S3", 300)]


# ------------------------------------------------------------------ bigquery
def test_snapshot_to_rows():
    rows = snapshot_to_rows(DelaySnapshot("http://feed", 1_700_000_000, [("T1", "S3", 600)]))
    assert len(rows) == 1
    row = rows[0]
    assert row["trip_id"] == "T1"
    assert row["stop_id"] == "S3"
    assert row["delay_seconds"] == 600
    assert row["feed_url"] == "http://feed"
    assert row["snapshot_ts"].startswith("20")  # ISO timestamp


def test_build_query_record():
    record = build_query_record(
        origin="S1",
        destination="S3",
        service_date="2024-06-07",
        departure_seconds=28800,
        algorithm="astar",
        used_realtime=True,
        found=True,
        arrival_seconds=30600,
        total_seconds=1800,
        num_legs=1,
        latency_ms=2.5,
        query_epoch=1_700_000_000,
    )
    assert record["origin"] == "S1"
    assert record["service_date"] == "2024-06-07"
    assert record["algorithm"] == "astar"
    assert record["used_realtime"] is True
    assert record["arrival_seconds"] == 30600
    assert record["query_ts"].startswith("20")
