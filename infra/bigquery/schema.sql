-- BigQuery schema for transit-router analytics (the "cold" historical store).
-- Run once per project:  bq query --use_legacy_sql=false < infra/bigquery/schema.sql
-- (substitute your dataset for `transit`).

-- One row per (trip, stop) delay, per 30-second snapshot. This is the firehose:
-- partitioned by day and clustered by trip so "how late is route X at 8am?"
-- scans only the relevant partitions/blocks instead of the whole table.
CREATE TABLE IF NOT EXISTS `transit.delay_snapshots` (
  snapshot_ts    TIMESTAMP NOT NULL,
  feed_url       STRING,
  trip_id        STRING NOT NULL,
  stop_id        STRING NOT NULL,
  delay_seconds  INT64 NOT NULL
)
PARTITION BY DATE(snapshot_ts)
CLUSTER BY trip_id, stop_id;

-- One row per routing request served by the API.
CREATE TABLE IF NOT EXISTS `transit.route_queries` (
  query_ts           TIMESTAMP NOT NULL,
  service_date       DATE,
  origin             STRING NOT NULL,
  destination        STRING NOT NULL,
  departure_seconds  INT64,
  algorithm          STRING,
  used_realtime      BOOL,
  found              BOOL,
  arrival_seconds    INT64,
  total_seconds      INT64,
  num_legs           INT64,
  latency_ms         FLOAT64
)
PARTITION BY DATE(query_ts)
CLUSTER BY origin, destination;
