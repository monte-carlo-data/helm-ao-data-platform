-- Monte Carlo records how long a batch's reader waits for its results, so the llm-worker can
-- work on the most urgent batch first and stop on a batch nobody is waiting for. A batch from an
-- older writer leaves it NULL.
ALTER TABLE otel_traces.llm_batches ON CLUSTER '{cluster}'
    ADD COLUMN IF NOT EXISTS max_wait_seconds Nullable(UInt32);
