"""Google Cloud integration for transit-router.

This package contains the glue that runs the system on GCP:

* :mod:`config`        — settings read from environment variables.
* :mod:`snapshot`      — the delay-snapshot message shared across components.
* :mod:`pubsub`        — publish snapshots to Pub/Sub (poller side).
* :mod:`redis_store`   — write/read hot delay state in Memorystore (Redis).
* :mod:`bigquery_sink` — append cold history to BigQuery.
* :mod:`poller`        — Cloud Run job: poll the feed, publish to Pub/Sub.
* :mod:`subscriber`    — consume Pub/Sub, fan out to Redis + BigQuery.

The FastAPI routing service lives in :mod:`transit_router.api`.

Heavy GCP client libraries are imported lazily inside the classes that need
them, so importing this package (and running the unit tests with fakes) does not
require ``redis`` or ``google-cloud-*`` to be installed.
"""
