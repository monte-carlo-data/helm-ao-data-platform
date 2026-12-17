-- Expose resolved user identity while preserving every existing span field.
CREATE OR REPLACE VIEW otel_traces.spans ON CLUSTER '{cluster}'
AS SELECT
    service_name,
    trace_id,
    span_id,
    parent_span_id,
    span_name,
    start_time,
    end_time,
    duration_ns,
    status_code,
    status_message,
    exception_type,
    exception_message,
    model,
    workflow,
    task,
    conversation_id,
    is_llm_call,
    is_tool_call,
    prompt_tokens,
    completion_tokens,
    total_tokens,
    has_prompts,
    has_completions,
    resource_attributes,
    resource_attributes_keys,
    span_attributes,
    span_attributes_keys,
    `events.timestamp`,
    `events.name`,
    `events.attributes`,
    `links.trace_id`,
    `links.span_id`,
    `links.trace_state`,
    `links.attributes`,

    arrayMap(
        (m, i) -> CAST((
            i = length(prompts),
            i = 1,
            m.message,
            m.position,
            m.role
        ) AS Tuple(
            is_end   Bool,
            is_start Bool,
            message  String,
            position UInt16,
            role     LowCardinality(String)
        )),
        prompts, arrayEnumerate(prompts)
    ) AS prompts,

    arrayMap(
        (m, i) -> CAST((
            i = length(completions),
            i = 1,
            m.message,
            m.position,
            m.role,
            m.tool_calls
        ) AS Tuple(
            is_end     Bool,
            is_start   Bool,
            message    String,
            position   UInt16,
            role       LowCardinality(String),
            tool_calls Array(Tuple(id String, name LowCardinality(String), arguments String))
        )),
        completions, arrayEnumerate(completions)
    ) AS completions,
    user_name

FROM otel_traces.spans_normalized;
