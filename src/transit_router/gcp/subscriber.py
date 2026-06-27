"""Pub/Sub subscriber — fans a delay snapshot out to Redis (hot) and BigQuery (cold).

Runs as an always-on Cloud Run service (min-instances=1) doing a streaming pull.
For each message it:

1. writes the snapshot into Redis (replacing the live delay state), and
2. appends the snapshot rows to BigQuery (history).

In a larger deployment these would be **two separate Pub/Sub subscriptions** on
the same topic (one per sink) so a slow BigQuery load never delays the Redis
update — Pub/Sub fan-out makes that a config change, not a code change. Here a
single handler does both for simplicity; the sinks are independent objects.
"""

from __future__ import annotations

from typing import Optional, Protocol

from transit_router.gcp.config import Settings
from transit_router.gcp.snapshot import DelaySnapshot


class SnapshotSink(Protocol):
    def write(self, snapshot: DelaySnapshot) -> None: ...


def handle_message(
    data: bytes,
    redis_sink: Optional[SnapshotSink],
    bq_write,  # callable(DelaySnapshot) -> None, or None
) -> DelaySnapshot:
    """Process one Pub/Sub message body. Returns the parsed snapshot."""
    snapshot = DelaySnapshot.from_json_bytes(data)
    if redis_sink is not None:
        redis_sink.write(snapshot)
    if bq_write is not None:
        bq_write(snapshot)
    return snapshot


def _build_sinks(settings: Settings):
    from transit_router.gcp.bigquery_sink import BigQuerySink
    from transit_router.gcp.redis_store import RedisDelayWriter, connect_redis

    redis_sink = RedisDelayWriter(
        connect_redis(settings.redis_host, settings.redis_port),
        settings.redis_delays_key,
        settings.redis_ttl_seconds,
    )
    bq = BigQuerySink(
        settings.project_id,
        settings.bq_dataset,
        settings.bq_snapshots_table,
        settings.bq_queries_table,
    )
    return redis_sink, bq


def pull_once(settings: Settings, redis_sink, bq_write, max_messages=100, timeout=25) -> int:
    """Drain currently-available messages once, then exit. Returns count applied.

    Used to run the subscriber as a Cloud Run *job* (which needs no HTTP port),
    ideal for a one-shot end-to-end test. A synchronous pull waits up to
    ``timeout`` seconds for messages to arrive.
    """
    from google.cloud import pubsub_v1

    subscriber = pubsub_v1.SubscriberClient()
    sub_path = subscriber.subscription_path(settings.project_id, settings.pubsub_subscription)
    response = subscriber.pull(
        request={"subscription": sub_path, "max_messages": max_messages},
        timeout=timeout,
    )
    ack_ids, count = [], 0
    for received in response.received_messages:
        snap = handle_message(received.message.data, redis_sink, bq_write)
        print(f"Applied snapshot: {len(snap.delays)} delay rows")
        ack_ids.append(received.ack_id)
        count += 1
    if ack_ids:
        subscriber.acknowledge(request={"subscription": sub_path, "ack_ids": ack_ids})
    return count


def main() -> int:  # pragma: no cover - requires live Pub/Sub
    import sys

    settings = Settings.from_env()
    redis_sink, bq = _build_sinks(settings)

    if "--once" in sys.argv:
        n = pull_once(settings, redis_sink, bq.write_snapshot)
        print(f"Drained {n} message(s) and exiting.")
        return 0

    # Default: always-on streaming pull (Cloud Run service with CPU always on).
    from google.cloud import pubsub_v1

    subscriber = pubsub_v1.SubscriberClient()
    sub_path = subscriber.subscription_path(settings.project_id, settings.pubsub_subscription)

    def callback(message) -> None:
        try:
            snap = handle_message(message.data, redis_sink, bq.write_snapshot)
            print(f"Applied snapshot: {len(snap.delays)} rows")
            message.ack()
        except Exception as exc:  # nack -> Pub/Sub redelivers
            print(f"Failed to apply snapshot: {exc}")
            message.nack()

    future = subscriber.subscribe(sub_path, callback=callback)
    print(f"Listening on {sub_path}")
    try:
        future.result()
    except KeyboardInterrupt:
        future.cancel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
