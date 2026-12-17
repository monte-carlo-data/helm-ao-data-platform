-- Warehouse compute attributed to the SQL queries an agent ran, written by Monte Carlo
-- (monte_carlo user) from the warehouse's query attribution view. One row per query.
--
-- A span's query_id joins root_query_id within the agent's warehouse. Child queries keep
-- their own rows under the root, so their compute sums under it.
--
-- attributed_compute is in compute_unit, for example 'snowflake_credits'. It is not money.
--
-- Each collection re-writes every row in its lookback with a newer updated_time.
-- ReplicatedReplacingMergeTree(updated_time) keeps the newest row per query within a
-- start_time day at merge. A merge never joins copies on different days. Before a merge,
-- an older copy also stays queryable. Reads keep the newest copy themselves (argMax by
-- updated_time, or FINAL). A writer must state updated_time: a row without it stores the
-- epoch and loses to every other copy.
--
-- The 30-day TTL matches the spans; the schema Job's ttlDays ALTER is the source of truth
-- on upgrades.
CREATE TABLE IF NOT EXISTS otel_traces.agent_query_attribution ON CLUSTER '{cluster}'
(
    `account_uuid` UUID,
    `warehouse_uuid` UUID,
    `query_id` String,
    `root_query_id` String,
    `start_time` DateTime64(6),
    `end_time` DateTime64(6),
    `attributed_compute` Float64,
    `compute_unit` LowCardinality(String),
    `updated_time` DateTime64(9)
)
ENGINE = ReplicatedReplacingMergeTree(updated_time)
PARTITION BY toDate(start_time)
ORDER BY (warehouse_uuid, root_query_id, query_id)
TTL start_time + toIntervalDay(30);

-- One row per warehouse and agent: the newest collection that read the agent's queries
-- without an error, including a collection that found none. collected_through is the end
-- of the range that collection covered. A read uses it to tell an agent with no attributed
-- queries from one that was not collected.
--
-- Current-state metadata: no TTL and no PARTITION BY, so a paused agent keeps its last
-- watermark. ReplicatedReplacingMergeTree(collected_through) keeps the highest value per
-- key at merge, so a late or retried write with an older value never moves it back. Until
-- a merge runs, the older row stays queryable, so reads take
-- max(collected_through) ... GROUP BY warehouse_uuid, agent_uuid, which gives the same
-- answer before and after merges.
--
-- updated_time is provenance only, not a liveness signal. An INSERT whose column list
-- leaves it out lets block dedup drop an identical re-send, so the stamp does not move.
-- A bare FORMAT JSONEachRow insert stamps every copy.
CREATE TABLE IF NOT EXISTS otel_traces.agent_query_attribution_watermark ON CLUSTER '{cluster}'
(
    `account_uuid` UUID,
    `warehouse_uuid` UUID,
    `agent_uuid` UUID,
    `collected_through` DateTime64(6),
    `updated_time` DateTime64(9) DEFAULT now64(9)
)
ENGINE = ReplicatedReplacingMergeTree(collected_through)
ORDER BY (warehouse_uuid, agent_uuid);
