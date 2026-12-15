-- Name the full JSON column so inserts that omit span_attributes get its empty default.
ALTER TABLE otel_traces.spans_normalized ON CLUSTER '{cluster}'
ADD COLUMN IF NOT EXISTS platform_export_marker LowCardinality(String)
MATERIALIZED toString(getSubcolumn(span_attributes, 'montecarlo.agent_mcon'));
