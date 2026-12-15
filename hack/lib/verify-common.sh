# shellcheck shell=bash
#
# verify-common.sh — shared helpers for the verify-deployment-{aws,azure,gcp}.sh
# post-deployment verification scripts in the parent directory.
#
# This file is meant to be *sourced*, not executed:
#
#   SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
#   source "$SCRIPT_DIR/lib/verify-common.sh"
#
# It provides the presentation helpers (banner/run_cmd/pass/fail + colours), the
# ClickHouse exec helpers, and the cloud-independent checks that are identical across
# all three clouds: the least-privilege user model and the zone-spread assertion.
# Cloud-specific checks (gateway/DNS/LB, AWS IRSA/NLB, StorageClass, smoke test, etc.)
# stay in the per-cloud scripts.
#
# Sourcing scripts must have `set -euo pipefail` in effect. Helpers that read cluster
# state resolve $NS (namespace) and $CH_POD (ClickHouse pod) at call time, so those
# must be set before the helper is *called* (they need not exist when this is sourced).

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

STEP=0

banner() {
  STEP=$((STEP + 1))
  echo ""
  echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════════════════════════════════════════${RESET}"
  echo -e "${BOLD}${CYAN}  CHECK ${STEP}: $1${RESET}"
  echo -e "${BOLD}${CYAN}════════════════════════════════════════════════════════════════════════════════════════${RESET}"
}

run_cmd() {
  local desc="$1"
  shift
  echo ""
  echo -e "  ${YELLOW}▸ ${desc}${RESET}"
  echo -e "  ${BOLD}\$ $*${RESET}"
  echo ""
  # Run and capture; stream output indented.
  "$@" 2>&1 | sed 's/^/    /'
}

pass() {
  echo ""
  echo -e "  ${GREEN}✔ PASS: $1${RESET}"
}

fail() {
  echo ""
  echo -e "  ${RED}✖ FAIL: $1${RESET}"
  exit 1
}

# Run a ClickHouse query as a given user via `kubectl exec` into the ClickHouse pod.
# Password ($2) is fed over the exec *stdin* stream, never on the exec command array — so it
# stays out of clickhouse-client's argv, the ClickHouse query_log, this script's output (incl.
# run_cmd's command echo), AND the kube-apiserver exec audit requestURI (which records the
# command array, not stdin). The user ($1) and SQL ($3) still travel on argv, but neither is
# sensitive. Requires $NS and $CH_POD.
ch_exec() {  # user pw sql
  # shellcheck disable=SC2016  # $1/$2/$p are expanded by the inner `sh -c`, not the outer shell — intentional.
  printf '%s\n' "$2" | kubectl exec -i -n "$NS" "$CH_POD" -- \
    sh -c 'IFS= read -r p; CLICKHOUSE_PASSWORD="$p" clickhouse-client --user "$1" --query "$2"' _ "$1" "$3"
}
ch_query() { ch_exec "$1" "$2" "$3" 2>/dev/null || true; }

# Fetch a per-user ClickHouse password from its Secret. ch_as runs a query and captures both
# stdout and stderr. Both tolerate non-zero (set -euo pipefail is on): callers inspect the
# *output*, not the exit status — a missing secret yields "" and a denied query yields the error
# text, so the explicit guards/assertions below fire and print instead of the script dying
# silently mid-check.
ch_pw() { kubectl get secret -n "$NS" "$1" -o jsonpath='{.data.password}' 2>/dev/null | base64 -d 2>/dev/null || true; }
ch_as() { ch_exec "$1" "$2" "$3" 2>&1 || true; }

# Read a single annotation value off a Service, "" if absent. The key travels through jq as a
# --arg (a data binding), never interpolated into the filter string — so a key containing jq
# metacharacters can't alter the query. Requires $NS.
svc_annotation() {  # svc key
  kubectl get svc -n "$NS" "$1" -o json 2>/dev/null | jq -r --arg k "$2" '.metadata.annotations[$k] // empty' || true
}

expect_grant() {  # label user pw needle
  if ch_as "$2" "$3" "SHOW GRANTS" | grep -qiF "$4"; then pass "$1"; else fail "$1 — expected grant missing: $4"; fi
}
# expect_privilege / forbid_privilege use CHECK GRANT, not a SHOW GRANTS string match: ClickHouse
# collapses privileges on one object into a single line, so a per-table needle misses a
# db-wide grant (GRANT SELECT, INSERT ON otel_traces.*) even though the user HAS the privilege.
# Two caveats shape the call sites. The privilege string needs its ON clause — the bare form
# (CHECK GRANT ACCESS MANAGEMENT) is a SYNTAX_ERROR, and ch_as folds stderr into stdout, so a
# malformed call fails the run at the grep below rather than asserting anything. And CHECK GRANT
# has containment semantics: checking a wider object than the grant covers answers 0, so a
# database-wide check cannot see a per-table grant (verified on 26.4.3).
expect_privilege() {  # label user pw privilege — asserts CHECK GRANT <privilege> = 1
  local o; o=$(ch_as "$2" "$3" "CHECK GRANT $4")
  if echo "$o" | grep -qiE "exception|access_denied"; then fail "$1 — CHECK GRANT failed: $o"
  elif [ "$(echo "$o" | tr -d '[:space:]')" = "1" ]; then pass "$1"
  else fail "$1 — expected privilege held, got: $o"; fi
}
forbid_privilege() {  # label user pw privilege — asserts CHECK GRANT <privilege> = 0
  local o; o=$(ch_as "$2" "$3" "CHECK GRANT $4")
  if echo "$o" | grep -qiE "exception|access_denied"; then fail "$1 — CHECK GRANT failed: $o"
  elif [ "$(echo "$o" | tr -d '[:space:]')" = "0" ]; then pass "$1"
  else fail "$1 — unexpected privilege held: $4 (got: $o)"; fi
}
# forbid_grant is the complement for absence-of-a-privilege-at-any-scope: a bare token needle
# ("INSERT") survives collapsing, because every render of the privilege contains it, and it sees
# per-table grants that a db-wide CHECK GRANT cannot. Its blind spot is a privilege arriving via
# a role, which SHOW GRANTS does not expand — pair it with a CHECK GRANT line where that matters.
forbid_grant() {  # label user pw needle — asserts the needle is absent from SHOW GRANTS
  # Fail closed: positively confirm SHOW GRANTS ran before trusting "needle absent" = grant
  # absent. ch_as swallows the exit status and folds stderr into stdout, so a transient failure
  # (pod restart, apiserver blip) yields error text without the needle — which a bare needle
  # grep would read as PASS.
  local o; o=$(ch_as "$2" "$3" "SHOW GRANTS")
  if echo "$o" | grep -qiE "exception|access_denied|not enough priv" || ! echo "$o" | grep -qiF "GRANT"; then
    fail "$1 — could not read grants (SHOW GRANTS failed or returned no grant lines): $o"
  elif echo "$o" | grep -qiF "$4"; then
    fail "$1 — unexpected grant: $4"
  else
    pass "$1"
  fi
}
expect_ok() {     # label user pw sql
  local o; o=$(ch_as "$2" "$3" "$4")
  if echo "$o" | grep -qiE "exception|access_denied|not enough priv"; then fail "$1 — $o"; else pass "$1"; fi
}
expect_denied() { # label user pw sql
  local o; o=$(ch_as "$2" "$3" "$4")
  if echo "$o" | grep -qiE "access_denied|not enough priv"; then pass "$1"; else fail "$1 — expected ACCESS_DENIED, got: $o"; fi
}
expect_match() {  # label user pw sql needle — asserts the query runs AND its output contains the needle
  local o; o=$(ch_as "$2" "$3" "$4")
  if echo "$o" | grep -qiE "exception|access_denied|not enough priv"; then fail "$1 — $o"
  elif echo "$o" | grep -qiF "$5"; then pass "$1"
  else fail "$1 — expected output missing: $5 (got: $o)"; fi
}
expect_rows() {   # label user pw sql — polls a scalar count() query, asserting the result is >= 1
  # Retries a few times before failing: a count() against a Replicated* table can read 0 on the
  # pinned $CH_POD for a moment right after an insert while replication catches up (e.g. the
  # llm_worker_info marker under replicasCount: 2). Mirrors the smoke-test's eventual-consistency
  # poll. A hard error (exception/access-denied) fails immediately — that is not a lag condition.
  local o n attempts=6
  for ((i = 1; i <= attempts; i++)); do
    o=$(ch_as "$2" "$3" "$4")
    if echo "$o" | grep -qiE "exception|access_denied|not enough priv"; then fail "$1 — $o"; fi
    n=$(printf '%s' "$o" | tr -d '[:space:]')
    [[ "$n" =~ ^[0-9]+$ && "$n" -ge 1 ]] && { pass "$1 (${n} row(s))"; return; }
    [[ "$i" -lt "$attempts" ]] && sleep 2
  done
  fail "$1 — expected a row (count >= 1) within ${attempts} attempts, got: $o"
}

# ─────────────────────────────────────────────────────────────────────────────
# ClickHouse least-privilege user model
#
# Each user authenticates and holds the expected grants, and the security-critical
# denials are enforced. Queries run as each user over the pod's local port via
# `kubectl exec`, so this works while the users' networks/ip include loopback (the
# default). Once per-caller network scoping restricts a user to specific external
# CIDRs, the loopback path stops working for that user and these checks must move to
# the Service endpoint.
#
# Requires $NS and $CH_POD, plus $CH_PASSWORD (otel user) and $CH_READ_PW (readonly_user)
# set by the caller; reads $VERIFY_OTEL_RESTRICTED. The caller must also set
# $VERIFY_LLM_CLOUD / $VERIFY_LLM_PROVIDER to this deployment's expected (cloud, provider)
# pair (aws/bedrock, azure/foundry, gcp/vertex) — the seeded-marker check asserts those values.
# ─────────────────────────────────────────────────────────────────────────────
verify_clickhouse_user_model() {
  # Fail loudly if the cluster-state contract is unmet: with $NS or $CH_POD empty, every kubectl
  # exec below emits a usage error that matches none of expect_ok's failure patterns, so the grant
  # checks would PASS vacuously against no cluster at all.
  : "${NS:?NS must be set}"
  : "${CH_POD:?CH_POD must be set}"
  banner "ClickHouse least-privilege user model"

  local SO_PW WK_PW MC_PW AD_PW
  SO_PW=$(ch_pw ao-clickhouse-schema-owner-credentials)
  WK_PW=$(ch_pw ao-clickhouse-llm-worker-credentials)
  MC_PW=$(ch_pw ao-clickhouse-monte-carlo-credentials)
  AD_PW=$(ch_pw ao-clickhouse-admin-credentials)
  # otel password = $CH_PASSWORD; readonly_user = $CH_READ_PW (both set by the caller).
  local pair name pw
  for pair in "schema_owner:$SO_PW" "llm_worker:$WK_PW" "monte_carlo:$MC_PW"; do
    name="${pair%%:*}"; pw="${pair#*:}"
    [[ -z "$pw" ]] && fail "ClickHouse per-user secret for '$name' is missing — this cluster predates the least-privilege user model (chart not yet migrated)."
  done

  # schema_owner — owns the schema (DDL); deliberately has no access management rights.
  expect_grant   "schema_owner holds DDL on otel_traces"     schema_owner "$SO_PW" "CREATE TABLE"
  forbid_privilege "schema_owner has no access management"   schema_owner "$SO_PW" "ACCESS MANAGEMENT ON *.*"
  # SHOW USERS is an access-management-gated op that creates no entity, so it stays correct on
  # re-runs. A CREATE USER probe could false-FAIL on a leftover user (ALREADY_EXISTS, not denied),
  # and schema_owner lacks the privilege to drop it for cleanup.
  expect_denied  "schema_owner cannot manage users"          schema_owner "$SO_PW" "SHOW USERS"

  # llm_worker — queue read/write only; must NOT read telemetry.
  expect_ok      "llm_worker reads the queue"                llm_worker "$WK_PW" "SELECT count() FROM otel_traces.llm_batches"
  expect_grant   "llm_worker can append results"             llm_worker "$WK_PW" "INSERT ON otel_traces.llm_results"
  # The schema Job seeds exactly one row into llm_worker_info carrying this deployment's
  # (cloud, provider). Assert those specific values are present — not merely that some row exists
  # — so a swapped llmWorkerCloud mapping (wrong cloud for a provider) is caught here, not only at
  # render time. The expected pair is cloud-specific, set by the calling per-cloud script.
  : "${VERIFY_LLM_CLOUD:?VERIFY_LLM_CLOUD must be set by the calling script}"
  : "${VERIFY_LLM_PROVIDER:?VERIFY_LLM_PROVIDER must be set by the calling script}"
  expect_rows    "llm_worker reads its seeded ${VERIFY_LLM_CLOUD}/${VERIFY_LLM_PROVIDER} marker" \
    llm_worker "$WK_PW" \
    "SELECT count() FROM otel_traces.llm_worker_info WHERE cloud='${VERIFY_LLM_CLOUD}' AND provider='${VERIFY_LLM_PROVIDER}'"
  expect_grant   "llm_worker writes its cloud/provider marker" llm_worker "$WK_PW" "INSERT ON otel_traces.llm_worker_info"
  expect_denied  "llm_worker cannot read telemetry"          llm_worker "$WK_PW" "SELECT count() FROM otel_traces.spans_normalized"
  expect_denied  "llm_worker cannot write telemetry"         llm_worker "$WK_PW" "INSERT INTO otel_traces.otel_traces (Timestamp) VALUES (now())"

  # monte_carlo — reads everything, produces to the queue, and writes the conversation turn rollup
  # (sql/0022 columns, sql/0023 cursor). It must still not write raw telemetry or metrics: the
  # rollup grants are per-table, so the denials below are what keep the ingest path out of reach.
  expect_ok      "monte_carlo reads telemetry"               monte_carlo "$MC_PW" "SELECT count() FROM otel_traces.spans_normalized"
  # system.numbers backs time-bucket / gap-fill queries (e.g. getTraceTimeSeries); reader bundle grant.
  expect_ok      "monte_carlo can read system.numbers"       monte_carlo "$MC_PW" "SELECT number FROM system.numbers LIMIT 1"
  expect_grant   "monte_carlo can produce to the queue"      monte_carlo "$MC_PW" "INSERT ON otel_traces.llm_inputs"
  expect_grant   "monte_carlo can produce to llm_batches"    monte_carlo "$MC_PW" "INSERT ON otel_traces.llm_batches"
  # CHECK GRANT (expect_privilege) rather than expect_grant's string match: if the grants are
  # later consolidated (GRANT SELECT, INSERT ON one table) the needles false-FAIL, while the
  # privilege check follows the consolidation.
  expect_privilege "monte_carlo writes conversation turns"     monte_carlo "$MC_PW" "INSERT ON otel_traces.conversations_normalized"
  expect_privilege "monte_carlo publishes the rollup cursor"   monte_carlo "$MC_PW" "INSERT ON otel_traces.conversation_rollup_watermarks"
  expect_privilege "monte_carlo writes the trajectory trigger ledger" monte_carlo "$MC_PW" "INSERT ON otel_traces.trajectory_trigger_ledger"
  expect_privilege "monte_carlo writes agent feedback" monte_carlo "$MC_PW" "INSERT ON otel_traces.agent_feedback"
  expect_privilege "monte_carlo writes agent turn links" monte_carlo "$MC_PW" "INSERT ON otel_traces.agent_turn_links"
  expect_privilege "monte_carlo writes agent query attribution" monte_carlo "$MC_PW" "INSERT ON otel_traces.agent_query_attribution"
  expect_privilege "monte_carlo writes the attribution watermark" monte_carlo "$MC_PW" "INSERT ON otel_traces.agent_query_attribution_watermark"
  expect_match "feedback carries its source" monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.agent_feedback" $'source\tLowCardinality(String)'
  expect_match "feedback preserves its span timestamp" monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.agent_feedback" $'feedback_span_time\tDateTime64(9)'
  expect_ok "monte_carlo reads code run links" monte_carlo "$MC_PW" "SELECT run_id, trace_id FROM otel_traces.code_agent_run_links LIMIT 0"
  expect_match "code run links support trace lookups" monte_carlo "$MC_PW" "SHOW CREATE TABLE otel_traces.code_agent_run_links FORMAT TSVRaw" 'PROJECTION by_trace'
  expect_match "code run links rebuild the projection during merges" monte_carlo "$MC_PW" "SHOW CREATE TABLE otel_traces.code_agent_run_links FORMAT TSVRaw" "deduplicate_merge_projection_mode = 'rebuild'"
  # ADD COLUMN IF NOT EXISTS matches by name only, so the table loop's existence check cannot
  # see a wrong-shaped column: a cluster where a draft 0022/0024 was hand-applied during
  # development keeps it forever and the schema job exits 0. Assert the shape the writer relies
  # on — the UInt64 widths (a UInt32 turn_errors_count wraps countIf() at 2^32, silently, and the
  # row arrives writer-marked and non-NULL so no marker catches it) and ingested_at's
  # MATERIALIZED kind (a DEFAULT would let a writer forge the stamp). DESCRIBE runs under the
  # reader bundle's SELECT; no system.columns grant needed.
  expect_match "turn_duration_seconds landed Nullable(Float64)"  monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.conversations_normalized" $'turn_duration_seconds\tNullable(Float64)'
  expect_match "turn_tokens landed Nullable(UInt64)"             monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.conversations_normalized" $'turn_tokens\tNullable(UInt64)'
  expect_match "turn_errors_count landed Nullable(UInt64)"       monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.conversations_normalized" $'turn_errors_count\tNullable(UInt64)'
  expect_match "written_by marker landed"                        monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.conversations_normalized" $'written_by\tLowCardinality(String)'
  expect_match "ingested_at landed MATERIALIZED, not DEFAULT"    monte_carlo "$MC_PW" "DESCRIBE TABLE otel_traces.spans_normalized" $'ingested_at\tDateTime64(9)\tMATERIALIZED'
  # The writer's ledger anti-join, cursor read, and duplicate assertion all read through
  # clusterAllReplicas, which READ ON REMOTE gates — not CLUSTER (verified on 26.2.15.4).
  # Unlike the other checks here, READ ON REMOTE takes NO ON clause — the bare form is the
  # only one that parses (an ON *.* form syntax-errors on 26.2.15.4 and 26.4.3).
  expect_privilege "monte_carlo can cluster-read"            monte_carlo "$MC_PW" "READ ON REMOTE"
  # The capability itself, probed the way the writer's own preflight probes it; WHERE 0 keeps it free.
  expect_ok      "monte_carlo cluster-reads the watermark table" monte_carlo "$MC_PW" "SELECT count() FROM clusterAllReplicas('otel', otel_traces.conversation_rollup_watermarks) WHERE 0"
  # The exact-guarantee read (the README's watermark note) syncs the turns table before reading
  # it. Privilege check only, no live probe: a real SYSTEM SYNC REPLICA waits out the replication
  # backlog on a lagging replica (minutes-to-hours after a restart, per the README's watermark
  # note), the statement takes no SETTINGS clause on this ClickHouse line (verified 26.2.15.4),
  # so a live probe would hang the whole run on replication state rather than misconfiguration.
  expect_privilege "monte_carlo can sync the turns table"      monte_carlo "$MC_PW" "SYSTEM SYNC REPLICA ON otel_traces.conversations_normalized"
  expect_denied  "monte_carlo cannot write raw telemetry"    monte_carlo "$MC_PW" "INSERT INTO otel_traces.otel_traces (Timestamp) VALUES (now())"
  # Canary for a database-wide INSERT grant: otel_metrics does not exist, and CHECK GRANT does no
  # object-existence short-circuit, so this answers 1 only if monte_carlo holds INSERT on
  # otel_traces.* (verified on 26.4.3). Per-table grants it cannot see get their own lines.
  forbid_privilege "monte_carlo holds no database-wide INSERT" monte_carlo "$MC_PW" "INSERT ON otel_traces.otel_metrics"
  # The rollup grants are per-table, so the normalized spans the rollup READS must stay unwritable.
  forbid_privilege "monte_carlo cannot write normalized spans" monte_carlo "$MC_PW" "INSERT ON otel_traces.spans_normalized"
  forbid_privilege "monte_carlo cannot write the trace-id index" monte_carlo "$MC_PW" "INSERT ON otel_traces.otel_traces_trace_id_ts"
  # The widening is INSERT-only by design (the template's grant comment: a stray write is not
  # correctable by re-writing, and an over-advanced cursor is correctable only by an operator
  # with ALTER). Pin that half too, so a future consolidation into GRANT ALL fails here.
  forbid_privilege "monte_carlo cannot alter the turns table"  monte_carlo "$MC_PW" "ALTER ON otel_traces.conversations_normalized"
  forbid_privilege "monte_carlo cannot drop the turns table"   monte_carlo "$MC_PW" "DROP ON otel_traces.conversations_normalized"
  forbid_privilege "monte_carlo cannot alter the cursor table" monte_carlo "$MC_PW" "ALTER ON otel_traces.conversation_rollup_watermarks"
  forbid_privilege "monte_carlo cannot drop the cursor table"  monte_carlo "$MC_PW" "DROP ON otel_traces.conversation_rollup_watermarks"

  # readonly_user — SELECT-only; readonly=2 profile blocks writes even without an explicit deny grant.
  expect_ok      "readonly_user reads telemetry"             readonly_user "$CH_READ_PW" "SELECT count() FROM otel_traces.spans_normalized"
  expect_ok      "readonly_user can read system.numbers"     readonly_user "$CH_READ_PW" "SELECT number FROM system.numbers LIMIT 1"
  # Two halves of the SELECT-only invariant, because neither check covers the other's blind
  # spot: the db-wide CHECK GRANT misses a per-table INSERT grant (containment), and the token
  # scan misses a privilege arriving via a role.
  forbid_privilege "readonly_user holds no database-wide INSERT" readonly_user "$CH_READ_PW" "INSERT ON otel_traces.*"
  forbid_grant   "readonly_user holds no INSERT grant at any scope" readonly_user "$CH_READ_PW" "INSERT"
  expect_denied  "readonly_user cannot write (runtime)"      readonly_user "$CH_READ_PW" "INSERT INTO otel_traces.otel_traces (Timestamp) VALUES (now())"

  # otel — always an ingester; its grant shape varies by restrictGrants state.
  #   Set VERIFY_OTEL_RESTRICTED=true to assert the INSERT-only (post-cutover) posture;
  #   leave unset (default) to warn-and-pass for pre-cutover clusters.
  if [[ "${VERIFY_OTEL_RESTRICTED:-false}" == "true" ]]; then
    expect_denied "otel is INSERT-only" otel "$CH_PASSWORD" "SELECT count() FROM otel_traces.otel_traces"
  elif ch_as otel "$CH_PASSWORD" "SELECT count() FROM otel_traces.otel_traces" | grep -qiE "access_denied|not enough priv"; then
    pass "otel is INSERT-only (restrictGrants enabled)"
  else
    echo -e "  ${YELLOW}⚠ otel can still read telemetry — restrictGrants not yet enabled (expected pre-cutover)${RESET}"
  fi

  # admin — only when enabled; superuser, reachable over loopback (this exec is loopback).
  # SHOW GRANTS renders as `GRANT ALL ON *.* TO admin WITH GRANT OPTION`, so the grant-all and
  # the grant-option are non-contiguous — check each substring separately (expect_grant is grep -F).
  if [[ -n "$AD_PW" ]]; then
    expect_grant "admin is a superuser"      admin "$AD_PW" "GRANT ALL ON *.*"
    expect_grant "admin can delegate grants" admin "$AD_PW" "WITH GRANT OPTION"
  else
    echo -e "  ${YELLOW}▸ admin user not enabled — skipping${RESET}"
  fi

  # Materialized views must run under schema_owner as their DEFINER.
  local mv
  for mv in otel_traces_trace_id_ts_mv spans_normalized_mv conversations_normalized_mv code_agent_feedback_mv code_agent_run_links_mv; do
    if ch_as schema_owner "$SO_PW" "SHOW CREATE TABLE otel_traces.$mv" | grep -qiE "DEFINER *= *\`?schema_owner\`?"; then
      pass "MV $mv runs as schema_owner (DEFINER)"
    else
      fail "MV $mv is not owned by schema_owner — the normalization cascade will break once otel is restricted."
    fi
  done

  pass "ClickHouse least-privilege user model verified."
}

# ─────────────────────────────────────────────────────────────────────────────
# Zone spread — replicas/voters occupy enough distinct zones, and distinct nodes
#
# The chart's hard topologySpreadConstraints (maxSkew: 1, minDomains, DoNotSchedule)
# are meant to guarantee one ClickHouse replica and one Keeper voter per zone. Before
# the minDomains fix that guarantee could silently fail: with a single eligible zone at
# scheduling time every replica packed into it, and a bound zonal PV then pinned them
# there for the StatefulSet's life — a cluster that reads as "Running" and healthy while
# it has already lost the single-AZ-failure tolerance HA exists for, until the first
# reschedule turns a co-located replica into a wiped one. Placement is not visible in any
# other check here, so read it directly: fail if a replica set's pod count doesn't match
# its CR's declared replicasCount, if it occupies fewer distinct zones than required, or
# if two pods share a node. The zone requirement is per-pod for ClickHouse, but for
# Keeper it honors the chart's keeper.zoneSpread.minDomains opt-out (voters packed 2+1
# across 2 AZs is a valid, documented reduced-HA posture): read the rendered minDomains
# from the live CHK's zone constraint and require that many distinct zones instead.
# Requires $NS.
# ─────────────────────────────────────────────────────────────────────────────

# Assert the pods matching a selector (a) match the CR's declared replica count,
# (b) occupy at least the required number of distinct zones, and (c) each sit on their
# own node (the chart's hostname anti-affinity is what keeps co-zoned voters off a
# shared node, where one node failure costs two of them — verify the outcome, not the
# rendered constraint). Fails if: the declared count can't be read (empty — never silently skip), the
# observed pod count differs from it (a half-built cluster, e.g. 1 of 2 replicas, must
# not pass), a pod is unscheduled (no node — an under-zoned cluster leaves the excess
# replica Pending), or its node carries no zone label. A terminating pod
# (deletionTimestamp set) is excluded so it can't inflate the count while still
# Running. Requires $NS and a precomputed node→zone TSV in $2. $1 = friendly name,
# $3 = label selector, $4 = declared replica count from the owning CR, $5 (optional) =
# required distinct zones — defaults to the pod count (one per zone).
_assert_distinct_zones() {  # friendly-name node-zone-tsv selector declared-count [min-zones]
  local what="$1" node_zones="$2" selector="$3" declared="$4" min_zones="${5:-$4}"
  local pod_nodes rows pods_n zones_n nodes_n pod node zone
  [[ -z "$declared" ]] && fail "$what — could not read the declared replica count from its CR; cannot verify zone spread."
  pod_nodes=$(kubectl get pods -n "$NS" -l "$selector" -o json 2>/dev/null \
    | jq -r '.items[] | select(.metadata.deletionTimestamp == null) | [.metadata.name, (.spec.nodeName // "")] | @tsv' \
    || true)
  [[ -z "$pod_nodes" ]] && fail "$what — no pods matched '$selector'; cannot verify zone spread."
  rows=""
  while IFS=$'\t' read -r pod node; do
    [[ -z "$pod" ]] && continue
    [[ -z "$node" ]] && fail "$what — pod '$pod' is not scheduled onto a node; an under-zoned cluster leaves replicas Pending."
    zone=$(printf '%s\n' "$node_zones" | awk -F'\t' -v n="$node" '$1 == n { print $2; exit }')
    [[ -z "$zone" ]] && fail "$what — node '$node' (pod '$pod') has no topology.kubernetes.io/zone label; cannot confirm zone spread."
    rows+="$pod"$'\t'"$node"$'\t'"$zone"$'\n'
  done <<< "$pod_nodes"
  printf '%s' "$rows" | sed 's/^/    /'
  pods_n=$(printf '%s' "$rows" | grep -c .)
  [[ "$pods_n" -ne "$declared" ]] && fail "$what — ${pods_n} pod(s) found for a declared replicasCount of ${declared}."
  # The zone floor can't exceed the pod count (the chart's render-time validation
  # forbids it), but clamp anyway so a bad CR read can't demand the impossible.
  [[ "$min_zones" -gt "$pods_n" ]] && min_zones="$pods_n"
  zones_n=$(printf '%s' "$rows" | awk -F'\t' 'NF { print $3 }' | sort -u | grep -c .)
  [[ "$zones_n" -lt "$min_zones" ]] && fail "$what — ${pods_n} replica(s) occupy only ${zones_n} distinct zone(s) of the ${min_zones} required; replicas are co-located and a single AZ failure can break the cluster."
  nodes_n=$(printf '%s' "$rows" | awk -F'\t' 'NF { print $2 }' | sort -u | grep -c .)
  [[ "$nodes_n" -lt "$pods_n" ]] && fail "$what — ${pods_n} replica(s) occupy only ${nodes_n} distinct node(s); replicas share a node and a single node failure can take out more than one."
  echo -e "  ${GREEN}  ${what}: ${pods_n} replica(s) across ${zones_n} distinct zone(s) (${min_zones} required) on ${nodes_n} distinct node(s)${RESET}"
}

verify_zone_spread() {
  : "${NS:?NS must be set}"
  banner "ClickHouse replicas and Keeper voters occupy enough distinct zones, on distinct nodes"
  local node_zones ch_expected keeper_expected keeper_min_zones
  node_zones=$(kubectl get nodes -o json 2>/dev/null \
    | jq -r '.items[] | [.metadata.name, (.metadata.labels["topology.kubernetes.io/zone"] // "")] | @tsv' \
    || true)
  [[ -z "$node_zones" ]] && fail "Could not read any nodes to resolve zones (listing nodes is cluster-scoped — check RBAC)."
  # Declared replica/voter counts, read the same way as CHECK 4's KEEPER_EXPECTED.
  ch_expected=$(kubectl get chi -n "$NS" otel \
    -o jsonpath='{.spec.configuration.clusters[0].layout.replicasCount}' 2>/dev/null || true)
  keeper_expected=$(kubectl get chk -n "$NS" otel \
    -o jsonpath='{.spec.configuration.clusters[0].layout.replicasCount}' 2>/dev/null || true)
  # The voters' zone floor is whatever the chart rendered into the CHK's zone
  # constraint — replicasCount by default, lower when keeper.zoneSpread.minDomains
  # opted down (a 2+1 packing is then the correct, verified shape, not a failure).
  # Select the constraint by topologyKey rather than by list position so a future
  # extra constraint can't silently take its place. Falls back to the
  # declared voter count (the strict one-per-zone check) if the field can't be read —
  # e.g. a pre-override CHK from an older chart.
  keeper_min_zones=$(kubectl get chk -n "$NS" otel -o json 2>/dev/null \
    | jq -r '[.spec.templates.podTemplates[]?.spec.topologySpreadConstraints[]?
              | select(.topologyKey == "topology.kubernetes.io/zone") | .minDomains]
             | first // empty' \
    || true)
  [[ -z "$keeper_min_zones" ]] && keeper_min_zones="$keeper_expected"
  _assert_distinct_zones "ClickHouse (chi=otel)"    "$node_zones" "clickhouse.altinity.com/chi=otel"        "$ch_expected"
  _assert_distinct_zones "Keeper (chk=otel)"        "$node_zones" "clickhouse-keeper.altinity.com/chk=otel" "$keeper_expected" "$keeper_min_zones"
  pass "ClickHouse replicas and Keeper voters are spread across the required zones and on distinct nodes."
}
