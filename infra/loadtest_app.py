"""A local API instance backed by a synthetic grid feed, for load testing.

Lets you benchmark the real HTTP routing path without GCP/Redis/BigQuery:

    PYTHONPATH=src:infra LOADTEST_GRID=18 \
        uvicorn loadtest_app:app --host 127.0.0.1 --port 8099 --workers 1

Then in another shell:  python infra/loadtest.py --url http://localhost:8099
"""

import os

from transit_router.api import create_app
from transit_router.benchmark import build_grid_feed
from transit_router.graph import TimeExpandedGraph

_grid = int(os.environ.get("LOADTEST_GRID", "18"))
_feed = build_grid_feed(grid=_grid)
_graph = TimeExpandedGraph.build(_feed)

# No delay provider / query sink: a pure routing instance.
app = create_app(_graph, _feed)
