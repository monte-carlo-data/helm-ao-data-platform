-- Resolve identity from the stored attributes, including spans already ingested.
-- ALIAS evaluates on reads and does not rewrite stored parts.
ALTER TABLE otel_traces.spans_normalized ON CLUSTER '{cluster}'
    ADD COLUMN IF NOT EXISTS user_name String ALIAS coalesce(
        nullIf(CAST(resource_attributes.user_name AS Nullable(String)), ''),
        nullIf(CAST(resource_attributes.snow.user.name AS Nullable(String)), ''),
        nullIf(CAST(span_attributes.montecarlo.user_name AS Nullable(String)), ''),
        nullIf(CAST(span_attributes.user.id AS Nullable(String)), ''),
        ''
    );
