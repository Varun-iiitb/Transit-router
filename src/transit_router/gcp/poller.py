"""Realtime ingestion — the Cloud Run job triggered every 30s by Cloud Scheduler.

Each invocation: fetch the GTFS-Realtime TripUpdates feed, parse it, propagate
delays along each trip's stops (using the static feed), and publish one snapshot
to Pub/Sub. It then exits — Cloud Scheduler invokes it again on the next tick.

The poller deliberately does *nothing else*: it doesn't touch Redis or BigQuery.
Those are downstream concerns reached through Pub/Sub, which is what lets this
job stay trivial and lets consumers evolve independently (see :mod:`pubsub`).
"""

from __future__ import annotations

import time
from typing import Callable, Optional

from transit_router.gcp.config import Settings
from transit_router.gcp.pubsub import PubSubPublisher, SnapshotPublisher
from transit_router.gcp.snapshot import DelaySnapshot
from transit_router.gtfs import load_feed
from transit_router.models import Feed
from transit_router.realtime import extract_delays, fetch_bytes, parse_feed


def poll_once(
    realtime_url: str,
    static_feed: Optional[Feed],
    publisher: SnapshotPublisher,
    clock: Callable[[], float] = time.time,
) -> DelaySnapshot:
    """Fetch + parse the feed once and publish a snapshot. Returns the snapshot."""
    message = parse_feed(fetch_bytes(realtime_url))
    delays = extract_delays(message, static_feed)
    snapshot = DelaySnapshot(
        feed_url=realtime_url,
        snapshot_epoch=int(clock()),
        delays=delays,
    )
    publisher.publish(snapshot)
    return snapshot


def main() -> int:
    settings = Settings.from_env()
    if not settings.realtime_url:
        raise SystemExit("GTFS_RT_URL is not set")

    # The static feed is loaded for delay propagation along trip stop sequences.
    static_feed = load_feed(settings.static_feed) if settings.static_feed else None
    publisher = PubSubPublisher(settings.project_id, settings.pubsub_topic)

    snapshot = poll_once(settings.realtime_url, static_feed, publisher)
    print(
        f"Published snapshot: {len(snapshot.delays)} delay rows, "
        f"{snapshot.delayed_trip_count()} trips delayed"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
