"""Publishing delay snapshots to Pub/Sub.

Why Pub/Sub sits between the poller and everything else
-------------------------------------------------------
The poller's only job is to fetch and parse the feed; it must not know who
consumes the result or how many consumers there are. Pub/Sub provides that
decoupling:

* **Independent lifecycles & scaling** — the poller runs on a 30s schedule; the
  Redis writer must be always-on; BigQuery loading is bursty. Each scales and
  fails independently. If the Redis writer is briefly down, Pub/Sub retains and
  redelivers messages; the poller never blocks or fails because of it.
* **Fan-out** — one published snapshot is delivered to *every* subscription.
  Adding a new consumer (a second analytics sink, an alerting service) is just a
  new subscription — no change to the poller.
* **Backpressure & retries** — at-least-once delivery with acks means a slow or
  crashed consumer doesn't lose data; messages wait until acked.

The publisher here is tiny and swappable so tests use :class:`InMemoryPublisher`.
"""

from __future__ import annotations

from typing import Protocol

from transit_router.gcp.snapshot import DelaySnapshot


class SnapshotPublisher(Protocol):
    def publish(self, snapshot: DelaySnapshot) -> str: ...


class InMemoryPublisher:
    """Records published snapshots; used in tests and local dry-runs."""

    def __init__(self) -> None:
        self.published: list[DelaySnapshot] = []

    def publish(self, snapshot: DelaySnapshot) -> str:
        self.published.append(snapshot)
        return f"in-memory-{len(self.published)}"


class PubSubPublisher:
    """Publishes snapshots to a real Pub/Sub topic.

    Imports ``google-cloud-pubsub`` lazily so this module loads without it.
    """

    def __init__(self, project_id: str, topic: str) -> None:
        from google.cloud import pubsub_v1  # lazy

        self._client = pubsub_v1.PublisherClient()
        self._topic_path = self._client.topic_path(project_id, topic)

    def publish(self, snapshot: DelaySnapshot) -> str:
        future = self._client.publish(
            self._topic_path,
            snapshot.to_json_bytes(),
            # Attributes are searchable/filterable without decoding the payload.
            feed_url=snapshot.feed_url,
            snapshot_epoch=str(snapshot.snapshot_epoch),
        )
        return future.result()  # message id; blocks until the publish is acked
