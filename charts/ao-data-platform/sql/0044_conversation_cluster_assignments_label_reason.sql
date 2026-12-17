-- Why each label was assigned. reasoning and model_id are set on labels a model
-- assigned, and empty on rule labels. rule_value is the conversation's value of the
-- rule's field and rule_threshold the bar it met, set on rules that compare one field
-- with a percentile bar, and NULL otherwise.
ALTER TABLE otel_traces.conversation_cluster_assignments ON CLUSTER '{cluster}'
    ADD COLUMN IF NOT EXISTS reasoning String DEFAULT '',
    ADD COLUMN IF NOT EXISTS model_id LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS rule_value Nullable(Float64),
    ADD COLUMN IF NOT EXISTS rule_threshold Nullable(Float64);
