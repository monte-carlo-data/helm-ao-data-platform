# ao-data-platform

Helm chart for the Monte Carlo data plane for Agent Observability.

Optional scheduled ClickHouse backups are available in chart 5.2.0. See
[backup setup and checks](docs/clickhouse-backups.md). They are disabled by default;
restore is not yet documented.

## Chart

### ao-data-platform

Deploys the observability data plane:
- Altinity ClickHouse Operator + ClickHouse installation (single shard, `clickhouse.replicasCount` replicas)
- ClickHouse Keeper ensemble (Raft coordination for replicated tables — 3 voters by default, `keeper.replicasCount: 1` for dev; see [ClickHouse replication and Keeper](#clickhouse-replication-and-keeper))
- OpenTelemetry Collector (traces pipeline)
- Schema migration Job (a plain `Job`, recreated per release revision, that runs on every install and upgrade)

The ClickHouse instance ships with production hardening: a capped memory ceiling (80% of the cgroup limit), `notice`-level logging, 7-day TTLs on system log tables, a startup probe with a 5-minute warmup window, and a writer-safe readiness probe (see [Writer-safe readiness](#writer-safe-readiness-ready)). Disruption protection comes from the ClickHouse operator, which creates a `PodDisruptionBudget` (`maxUnavailable: 1`) for the pods it manages — a circuit breaker for cluster automation (node drains, Kubernetes upgrades, node AMI rolls), not an HA mechanism. Do **not** add your own PDB selecting these pods: a pod matched by more than one PDB cannot be evicted at all (the Kubernetes eviction API rejects multi-PDB pods), which blocks node drains outright instead of rate-limiting them.

> **Upgrading an existing cluster:** the system-log TTLs only take effect when ClickHouse first *creates* each `system.*_log` table. If those tables already exist (any cluster that was running before this chart version), a restart will not apply the TTLs retroactively — `SHOW CREATE TABLE system.query_log` will show no TTL, which is expected, not a failure. To apply them on an existing cluster, run a one-time `ALTER TABLE system.<log> MODIFY TTL event_date + INTERVAL 7 DAY` per log table (or drop the tables and let ClickHouse recreate them on next flush).

> **Chart-version bumps no longer recreate ClickHouse:** the ClickHouse operator propagates only a fixed allowlist of stable labels onto the resources it generates. A chart-version bump changes the volatile `helm.sh/chart` label, but that label is no longer stamped onto the StatefulSet's immutable `volumeClaimTemplates`, so the bump no longer forces a delete/recreate of the ClickHouse StatefulSet.

> **Upgrading to 6.7.0:** The default Altinity 2.8.4 image deletes S3 files in batches and reads existing backups. Cleanup stays off by default. Large backups can still exceed the default 300-second wait. [Measure a full deletion](docs/backup-cleanup.md#measure-the-first-deletion) before relying on that limit.
>
> **Database-disk cleanup:** On 2.8.1 and 2.8.2 a failed S3 listing during local deletion can remove data from a backup you intend to keep. Chart 6.7.0 rejects local deletion on those images. If you keep an older image, set `clickhouse.backup.localCleanup.dryRun: true` before upgrading. An explicit image setting stays in effect, including for mirrors. Use the 2.8.4 digest from `values.yaml` for the fix and batching.
>
> With backups enabled, changing the image restarts the ClickHouse pods in turn. A single-copy installation is unavailable during its restart. Follow the [paused upgrade steps](docs/clickhouse-backups.md#tracking-file-format-and-upgrades) and record the paused Helm revision. If you collect backup metrics directly on port 7171, [review the endpoint change](docs/clickhouse-backups.md#operation-and-access).
>
> **Rolling back below 6.7.0:** Pause first. Returning to the 6.6.x default reinstalls 2.8.2 and restarts the pods again. Older charts reject an explicit 2.8.4 digest. Keep database-disk cleanup in preview and recheck the slower S3 deletion time before resuming deletion. See [rollback steps](docs/clickhouse-backups.md#rolling-back-below-670).

> **Upgrading to 6.6.0:** adds the `agent_query_attribution` and `agent_query_attribution_watermark` tables, and grants the `monte_carlo` user INSERT on both. `agent_query_attribution` holds the compute that the warehouse attributes to each SQL query an agent ran. Monte Carlo collects it from the warehouse. It follows `clickhouse.ttlDays`. `agent_query_attribution_watermark` records, per warehouse and agent, the end of the newest range Monte Carlo collected. It has no TTL. Monte Carlo checks that it can write both tables before it writes them, so it collects nothing here until the schema job adds them. The upgrade does not restart ClickHouse or Keeper pods. A `helm rollback` below 6.6.0 keeps the tables and their rows, but revokes the INSERT grants. Monte Carlo checks the grants hourly, so within an hour it stops writing here. The attribution rows keep the retention that the last 6.6.0 upgrade set. A `clickhouse.ttlDays` change made below 6.6.0 does not reach that table. The verify scripts' grant assertions catch a missing grant. A write never moves a watermark back. If Monte Carlo asks you to reset an agent's watermark so it can collect further back, delete that warehouse and agent's rows as `admin` with an `ALTER DELETE`, and run the two confirmations, as under **Operating `conversation_rollup_watermarks`** below. In the delete and both confirmations, use `agent_query_attribution_watermark` as the table and `warehouse_uuid = '<warehouse>' AND agent_uuid = '<agent>'` as the filter. Monte Carlo pauses its collection first, because a run dispatched before the delete writes a fresh watermark and undoes it. The next collection then reads up to 7 days back.

> **Upgrading to 6.5.0:** adds a materialized `platform_export_marker` column to `spans_normalized`, holding each span's `montecarlo.agent_mcon` as a string. Existing parts compute it when read. The feedback view also copies each feedback span's `montecarlo.agent_mcon` into `agent_feedback.agent_mcon`. Feedback spans without the attribute give an empty value. Rows written before the upgrade keep theirs empty until `clickhouse.ttlDays` removes them. Monte Carlo writes some agents' traces into this store itself, such as agents it collects from a data platform, and sets `montecarlo.agent_mcon` on their spans. For those agents it shows only feedback rows that carry their value, so without this version it shows them no feedback. The upgrade does not restart ClickHouse or Keeper pods. A rollback keeps the column and the markers already written. New feedback rows get an empty value again, so new feedback for those agents stops appearing.

> **Upgrading to 6.4.0:** adds four columns to `conversation_cluster_assignments` that record why each label was assigned. `reasoning` and `model_id` are set on labels a model assigned and are empty on rule labels. `rule_value` and `rule_threshold` hold the conversation's value and the bar it met, for rules that compare one field with a percentile bar, and are NULL otherwise. Rows written before the upgrade read as empty and NULL. Monte Carlo checks for the columns before it writes them, so it labels without reasons until the schema job adds them. The upgrade does not restart ClickHouse or Keeper pods. A rollback keeps the columns.

> **Upgrading to 6.3.0:** adds a nullable `max_wait_seconds` column to `llm_batches`: how long a batch's reader waits for its results. An llm-worker that reads it works the most urgent batch first, and closes out a batch whose reader has stopped waiting once a grace period has passed (`DEADLINE_GRACE_SECONDS` on the worker). Batches written without a wait, including those from before the upgrade, get the worker's 850-second default. That worker serves every database its ClickHouse user can see that holds `llm_batches`. The chart grants the `llm_worker` user only `otel_traces` tables, so it serves `otel_traces` alone. It ignores `CH_DATABASE`, which the chart keeps setting for older workers, and logs `ch_database_ignored` once at startup. A batch still pending when that worker starts, or resumes after a pause, is closed out as failed without a model call once it is more than the grace period past its deadline: about 16 minutes after it was written, for a batch with the default wait. The worker checks for the column every 10 minutes, so one that starts before the schema job adds it uses the default until then. The upgrade does not restart ClickHouse or Keeper pods. A rollback keeps the column.

> **Upgrading to 6.2.0:** new ClickHouse backups group their S3 tracking files into tar archives. Existing backups remain readable and are not rewritten. With backups enabled, `S3_COMPRESSION_FORMAT=tar` rolls the ClickHouse pods; installations with backups disabled are unaffected by this setting.
>
> 1. Apply `clickhouse.backup.schedule.suspend: true` in a separate deployment that keeps the chart version and other settings unchanged. With Helm, record this paused revision from `helm history <release>` for rollback.
> 2. Confirm no backup Job is active, then run the [authenticated `/backup/actions` check on every copy](docs/clickhouse-backups.md#check-that-backup-work-has-stopped). It includes commands that outlive their Job; `/backup/status` only shows the last action.
> 3. Upgrade while keeping `suspend: true`, and wait for all ClickHouse pods to finish rolling and become ready. Do not combine step 1 with the version bump.
> 4. Apply `clickhouse.backup.schedule.suspend: false` and verify the next scheduled backup's success log includes `Format: tar, embedded.`
>
> S3 deletion still defaults to a five-minute wait; `clickhouse.backup.cleanup.deleteTimeoutSeconds` makes it configurable when the total cleanup time is sufficient. The 6.2.0 chart uses an image that deletes data objects individually, so that release alone does not establish that large deletions fit. The image and deletion opt-in stay unchanged.
>
> **Rollback below 6.2.0:** removing the environment setting rolls the pods. Pause in a separate deployment at the current version and repeat the [idle check](docs/clickhouse-backups.md#check-that-backup-work-has-stopped) first. With Helm, roll back to the **paused old-chart revision recorded in step 1**, so the schedule stays paused. With Terraform, apply the older chart version with `suspend = true` kept in the same change. Once all copies are ready and the Secret named by `clickhouse.backup.user.secret` has refreshed to `compression_format: none`, resume and verify a `directory, embedded` backup. If a container still writes tar, pause, wait for idle operations, restart it after the Secret refresh, and recheck. Backups resume, possibly with one extra full that day, but **both S3 cleanup and database-disk record cleanup stop on every run while tar entries remain, even though the Jobs still report success**. Expect backups without cleanup until upgrading again; age alone cannot remove those entries. See [tracking-file format and upgrades](docs/clickhouse-backups.md#tracking-file-format-and-upgrades), [deletion time limits](docs/backup-cleanup.md#deletion-time-limits), and [measuring the first deletion](docs/backup-cleanup.md#measure-the-first-deletion).

> **Upgrading to 6.1.0:** adds a `capabilities` column to `llm_worker_info`. The llm-worker lists the request features it supports there, and Monte Carlo offers only the models this worker can call. An older worker writes no list, so models that need one of these features stay hidden until the worker is upgraded. The worker republishes its row every 10 minutes. After an upgrade, the list appears within 10 minutes of the schema job adding the column. After a rollback, the worker's row is current again within 10 minutes. The schema job now dates its seed row 1970-01-01, so a row the worker wrote always wins and an upgrade no longer clears it. If you switch `llmWorker.provider` while the worker is stopped, the previous provider's row stays current until the worker starts and writes its own. The upgrade does not restart ClickHouse or Keeper pods. A rollback keeps the column.

> **Upgrading to 6.0.0:** adds code-agent feedback ingestion and the compact `code_agent_run_links` table. Follow [Upgrading to 6.0.0](#upgrading-to-600) before sending feedback spans. Queries using the new feedback columns or `code_agent_run_links` require 6.0.0 or later and a completed schema job; they fail on missing columns or tables in older installs. Before upgrading, check ordinary application spans for the name `user_feedback` or `gen_ai.evaluation.name = user_feedback`; both become reserved in this release. Rename ordinary spans using that name and remove or change that attribute value. Both collector date-inference settings are required, including for custom endpoints and installs without TLS. Use trace IDs for runs that started before the schema job and collector rollout both completed; their run links may be incomplete. Feedback is retained separately and excluded from normalized traces, conversations, and trace time bounds. The schema job extends existing feedback tables without changing existing writers. Retention follows `clickhouse.ttlDays`. Feedback extraction runs during raw trace inserts, so a backlog of unmerged data in the shared `agent_feedback` table can also reject ordinary spans, including batches with no feedback. This dependency starts on install and remains after rollback because the feedback view is kept. Before rolling back below 6.0.0, stop sending feedback: an older chart can restore normalization that treats feedback as ordinary spans. A rollback retains the new tables, views, and rows. It restores older `spans_normalized_mv` behavior, while the trace-time view continues excluding feedback and the feedback views keep writing. Rolling back to a version without the feedback grants, such as 5.8.0, also revokes `monte_carlo` INSERT on `agent_feedback` and `agent_turn_links`; the 5.9.0 prerequisite retains those grants.

> **Upgrading to 5.9.0:** adds the `agent_feedback` and `agent_turn_links` tables, which hold end-user feedback on agent responses and map each rated turn to its trace, and grants the `monte_carlo` user INSERT on both. Both follow `clickhouse.ttlDays`. The upgrade does not restart ClickHouse or Keeper pods. A `helm rollback` below 5.9.0 revokes the INSERT grants while the tables and their rows remain. Monte Carlo checks the grants hourly, so within an hour it stops writing and reading feedback here, and the rows expire with `clickhouse.ttlDays`.

> **Upgrading to 5.8.0:** changes the default backup image to official Altinity 2.8.2. With backups enabled, that image change rolls ClickHouse pods; review and schedule the upgrade accordingly. S3 cleanup stays off by default. Its default preview policy changes to `daily-weekly`, which selects whole full-backup/incremental sets. Existing explicit `count-and-age` settings remain preview-only and do not describe the daily-weekly deletion list. Review a daily-weekly report with `dryRun: true`, then change only `dryRun` before permitting deletion. In 5.8.0, all copies must report 2.8.2 for deletion. Versioned buckets preserve older file versions only with restricted writer permissions; an optional expiry rule can remove them later. Test versioned cleanup, recovery, and eventual version expiry in an isolated AWS bucket before enabling them on existing backups. See [backup cleanup](docs/backup-cleanup.md), including its AWS role requirements.

> **Upgrading to 5.7.0:** adds optional removal of older backup records from database disks while keeping their completed backups in S3. `clickhouse.backup.localCleanup` is off by default; start with a preview. Its settings alone do not change ClickHouse or Keeper installations. Cleanup failures are logged separately from an already verified backup. See [database-disk record cleanup](docs/backup-local-cleanup.md) for the retained days, checks, and how to download the records again before recovery. This does not add an automatic restore procedure.

> **Upgrading to 5.5.0:** adds the `trajectory_trigger_ledger` table and grants the `monte_carlo` user INSERT on it. Conversation-scoped trajectory monitors record the trigger spans that alerted there, so overlapping monitor runs alert on each trigger once. The Monte Carlo-side monitor requires this version or later: its query reads the table, so on an older chart the query fails on the missing table. Its retention follows `clickhouse.ttlDays`. The upgrade does not restart ClickHouse or Keeper pods. A `helm rollback` below 5.5.0 keeps the table but revokes the INSERT grant, so the ledger INSERT fails with ACCESS_DENIED until the chart is upgraded again. The verify scripts' grant assertions catch this.

> **Upgrading to 5.4.0:** optional Prometheus endpoints for ClickHouse (`clickhouse.metrics.enabled`) and Keeper (`keeper.metrics.enabled`) on port 9363. Both are off by default, and upgrading with them off leaves ClickHouse and Keeper unchanged. Enabling either changes its installation spec, so the operator rolls those pods once. With the Keeper NetworkPolicy on, Keeper metrics also require `keeper.metrics.networkPolicyFrom`. New `clickhouse.podAnnotations` and `keeper.podAnnotations` (empty by default) carry the opt-in annotations that annotation-driven scrapers read. The collector no longer scrapes its own telemetry into its debug output, so the upgrade rolls the collector pods once; it still serves that telemetry on `<pod-ip>:8888`. Installs that override only `opentelemetry-collector.config.service.pipelines.metrics.exporters` lose those self-metrics from that exporter without any error, because the pipeline's receivers are now pinned to `[otlp]`. Scrape `<pod-ip>:8888` externally, or add `prometheus` back to that pipeline's `receivers`; the subchart's receiver scrapes every 10s under `job="opentelemetry-collector"`, not the former 30s `job="otel-collector"`. See [Metrics endpoints](#metrics-endpoints). The ClickHouse Service annotations and `clickhouse.hostname`, and the ClickHouse and Keeper `nodeSelector`, toleration `value`s, `storageClass` and `image`, now always render as strings, and `tolerationSeconds` as an integer, whether set unquoted in a values file or with `--set`. Previously a number or bool there (for example `dedicated: true`) passed `helm upgrade` but left the ClickHouse operator unable to read the installation, so no change to ClickHouse or Keeper rolled out until the value was fixed. Already-correct values render unchanged. A `tolerationSeconds` that is not an integer, including `""` or `false`, now fails the render.

> **Upgrading to 5.3.0:** optional backup retention previews report proposed removals with `cleanup.dryRun: true`. They are disabled by default and do not delete S3 backups. Upgrading from 5.2.0 with the same settings does not restart ClickHouse or Keeper pods; the cleanup changes affect the backup Job scripts and CronJob. A failed preview is reported separately and does not fail an already verified backup. See [cleanup previews](docs/backup-cleanup.md) before enabling.
>
> **Upgrading to 5.2.0:** upgrading with backups disabled leaves ClickHouse unchanged. Enabling `clickhouse.backup.enabled` rolls the ClickHouse pods once, keeping their data volumes, and moves them to the backup AWS ServiceAccount; the ClickHouse server itself then has S3 write access to the backup bucket through IRSA. Enabling backups also sets `s3.use_environment_credentials=0`: ordinary `s3()` queries, S3-engine tables, and direct `BACKUP`/`RESTORE ... S3(...)` requests that depended on role or environment credentials for private S3 access will fail. The backup disk and other SQL paths retain access; see [credential changes and limits](docs/clickhouse-backups.md). It also adds an ingress NetworkPolicy selecting the ClickHouse pods, allowing the chart's database, replication, and metrics ports while restricting port 7171 to backup Jobs. Add any custom listener ports before enabling backups. Later backup container image or resource changes roll the ClickHouse pods again, and a failed backup container takes its replica out of client service. Install with the schedule paused, check prerequisites, then resume it; see [backup setup and current limitations](docs/clickhouse-backups.md).

> Enabling backups also sets `fsGroup: 101` so the backup container can write to the shared data volume. The first restart may walk existing files to update permissions, extending startup on a large volume; a single-copy installation is unavailable during that restart. `OnRootMismatch` skips that work only when the volume root already has the required group and permissions, subject to the storage driver's behavior. Local backup pointer files keep growing on this same volume; check space and available file entries on every copy. A cleanup preview does not stop that growth; [database-disk record cleanup](docs/backup-local-cleanup.md) can remove older completed records. See [local disk growth](docs/backup-cleanup.md#local-disk-growth-and-s3-deletion).
>
> **Upgrading to 5.1.0:** the Keeper zone spread gains an explicit reduced-HA opt-out and a per-node hardening. `keeper.zoneSpread.minDomains` (default: unset = `replicasCount`, the existing one-voter-per-zone guarantee) lets clusters with fewer zones than voters schedule anyway — e.g. 3 voters on a 2-AZ cluster pack 2+1 (`maxSkew: 1` still forbids 3+0, and `DoNotSchedule` stays). This is a deliberate weaker posture, not a tuning knob: **losing the AZ holding 2 voters drops the ensemble below quorum**, turning ClickHouse readonly until that AZ recovers — a 3-AZ ensemble survives any single-AZ loss. The CHK pod template also gains required pod anti-affinity on `kubernetes.io/hostname` (one voter per node), so co-zoned voters can't share a node where one node failure would cost two of them. That podTemplate change **rolls the Keeper voters once** on upgrade (one at a time; each re-syncs from the Raft quorum — safe, but not a no-op). This affects no cluster on 4.3.0 or later: the zone floor already forces distinct zones, hence distinct nodes, so the roll lands each voter back where it was. The only way to hit the new rule is a pre-4.3.0 install upgrading directly with the opt-out set in the same step — its co-located voters then stick `Pending` on the roll until the packed AZ has enough eligible nodes (the same node-group + PVC procedure as the 4.3.0 note below).
>
> **Upgrading to 5.0.0:** a breaking major release — the ClickHouse SQL users leave the CHI `users:` spec for a static `users.d` fragment whose auth is substituted from an ESO-assembled secret, so each user can hold two valid passwords during a rotation. The upgrade rolls ClickHouse **once** (the pod template gains the auth-methods secret mount); every rotation after that is restartless. Direct consumers who set `clickhouse.<user>.externalSecret` need **no value changes**; consumers who patched the CHI `users:` spec must move their changes into the fragment — see [Upgrading to 5.0.0](#upgrading-to-500--users-leave-the-chi-users-spec).
>
> **Upgrading to 4.6.0:** adds the conversation turn rollup schema — the turn columns on `conversations_normalized`, the `conversation_rollup_watermarks` cursor table, and the `spans_normalized.ingested_at` arrival stamp — and grants the `monte_carlo` user INSERT on the two new-write tables (`conversations_normalized` and `conversation_rollup_watermarks`), plus `READ ON REMOTE` and `SYSTEM SYNC REPLICA` on `conversations_normalized`, for the Monte Carlo-side rollup writer, which requires this version or later. Mind the rollback direction: the schema is applied state and survives a rollback, but the grants are release state, re-rendered from the deployed chart. A `helm rollback` below 4.6.0 revokes that whole grant set — the INSERTs, the cluster reads (the writer's ledger anti-join, cursor read and duplicate assertion all go through `clusterAllReplicas`), and the exact-guarantee sync — while the tables and any written turns remain: the writer starts failing ACCESS_DENIED against a cluster whose schema is intact, and only the verify scripts' grant assertions see it.
>
> **Upgrading to 4.3.0:** the ClickHouse and Keeper zone topology spreads now set `minDomains` (equal to `replicasCount`), which makes the one-replica/voter-per-zone guarantee real. Previously `maxSkew: 1` alone did not enforce it: when only one zone had an eligible node at scheduling time, every replica/voter packed into that zone and a bound zonal PV then pinned them there for the StatefulSet's life — a cluster that reads as healthy while it has already lost the single-AZ-failure tolerance HA exists for. Before upgrading, check current placement — `kubectl get pods -o wide` against your nodes' zones — because the upgrade does not rebalance a cluster that's already packed this way. A fresh, under-zoned install still leaves the excess replicas/voters `Pending` until a node in the missing zone appears, same as before. A correctly-provisioned cluster (nodes already present in every zone) lands its pods back in the same zones they already occupy — but the upgrade still rolls every ClickHouse replica and Keeper voter one at a time, since the podTemplate changed; it is not a no-op. A cluster that was already co-located, though, hits the constraint on that same rolling restart: the recreated pod now fails it and sticks `Pending` — and adding a node in the missing zone will **not** fix it, because the pod's PVC is already bound to a zonal PV in the old zone whose `nodeAffinity` excludes the new one. The fix is to make sure the missing zone's node group exists, then delete the co-located pod **and its PVC** so it re-binds to a fresh PV in the empty zone — a Keeper voter re-syncs from the Raft quorum and a ClickHouse replica re-replicates from a surviving replica, both safe by design. `minDomains` is GA in Kubernetes 1.30, so the chart now declares `kubeVersion: ">=1.30.0-0"` — an install against an older cluster fails render rather than silently dropping the field — and it is valid only with `DoNotSchedule`, which is already set.
>
> **Upgrading to 4.0.0:** a breaking major release for gateway installs. When `gateway.enabled=true`, `gateway.provider` (`azure` or `gke`) is now **required with no default** — a gateway-enabled install that omits it fails render with `gateway.provider must be "azure" or "gke"`. This is deliberate: the chart is cloud-neutral, and a silent default would misroute a forgetful install (e.g. send a GKE user into an `azureDNS` error). Existing Azure gateway installs upgrading from ≤3.x must add **`gateway.provider: azure`** — a one-line change (the companion Terraform module sets it). Relatedly, `gateway.className` is no longer hard-defaulted; it is **derived** from `gateway.provider` (`azure`→`approuting-istio`, `gke`→`gke-l7-rilb`), with an explicit `gateway.className` still honored as an override. Non-gateway installs (the default, and all AWS installs) are unaffected.
>
> **Upgrading to 3.0.0:** a breaking major release — the default install shape changes. The schema SQL is now clustered-only — every table is a path-less `Replicated*` engine, all DDL (including the schema-Job TTL `ALTER`s) runs `ON CLUSTER '{cluster}'`, and `clickhouse.replicasCount` defaults to **2**. A bare install now deploys the prod HA shape (2 ClickHouse replicas + 3 Keeper voters, both hard-spread across zones); dev/single-AZ installs set both counts to `1`. **Installs upgrading with existing pre-3.0.0 (plain `MergeTree`) data must pin `clickhouse.replicasCount: 1` until the tables have been converted in place** — see [the migration ordering](#high-availability-and-the-migration-ordering). Readiness also switches from the operator-injected `/ping` to the writer-safe `/ready` handler: a replica partitioned from Keeper drops out of the Service until it rejoins, and a joining replica stays not-Ready through its registration/metadata phase — though it can turn Ready before its historical part fetches finish, so gate operational waits on `system.replicas`, not pod Ready (see [Writer-safe readiness](#writer-safe-readiness-ready)).
>
> **Upgrading to 2.3.0:** every install now renders a `ClickHouseKeeperInstallation` alongside the ClickHouse server — 3 Keeper voters with a hard one-voter-per-AZ topology spread by default. On clusters that can't schedule across three zones (local dev, single-AZ), the extra voters stay `Pending`; set `keeper.replicasCount: 1` there. The ClickHouse server is wired to Keeper from this version, but the tables are still plain `MergeTree` and don't use it yet — runtime behavior is otherwise unchanged. The Keeper client port ships network-isolated by a `NetworkPolicy` (inert on clusters without a NetworkPolicy engine) with a trimmed four-letter-word allowlist — see [Keeper network exposure and hardening](#keeper-network-exposure-and-hardening).

> **Telemetry retention** is controlled by `clickhouse.ttlDays` (default 30 days), covering the raw traces, the trace-id timestamp index, the normalized spans, the conversation turns (`conversations_normalized`), and their derived annotations (`conversation_eval_scores`, `span_eval_scores`, `conversation_cluster_assignments`, `trajectory_trigger_ledger`, `agent_feedback`, `agent_turn_links`, `code_agent_run_links`, `agent_query_attribution`). Unlike the system-log TTLs above, the schema migration Job re-applies this on every install and upgrade (`ALTER TABLE … MODIFY TTL`), so changing the value updates existing tables — no manual ALTER needed. The Job sets `materialize_ttl_after_modify = 0`, so the change is metadata-only: *raising* the TTL takes effect immediately, while *lowering* it purges newly-expired rows lazily on the next background merge rather than at once. To force an immediate purge after lowering, run `ALTER TABLE otel_traces.<table> MATERIALIZE TTL` per affected table. The `llm_*` worker queue tables (`llm_inputs`, `llm_results`, `llm_batches`) are LLM-pipeline state rather than telemetry and are **not** governed by this value — they keep a fixed 30-day TTL defined in their SQL. `llm_worker_info`, `conversation_rollup_watermarks` and `agent_query_attribution_watermark` are current-state control metadata and carry no TTL at all.

> **Operating `conversation_rollup_watermarks`.** The table holds one completeness cursor per `service_name`, published by the conversation turn rollup writer. Two operator facts follow from its engine (`ReplicatedReplacingMergeTree` versioned on the cursor itself). A cursor that has run ahead of what was actually written cannot be corrected by re-publishing a lower one — a lower cursor loses both the read and the merge by design — so correcting one means pausing the writer, deleting that `service_name`'s rows, and confirming the delete landed everywhere before resuming it. Pausing the writer is a Monte Carlo-side action, not a chart knob: the writer is Monte Carlo's scheduled job and reaches this cluster through the `monte_carlo` credential this chart provisions, so coordinate the pause with Monte Carlo before deleting. The delete is an `ALTER DELETE` and the confirmations read `system.mutations` and go through `clusterAllReplicas` (`READ ON REMOTE`) — no single service user holds that combination by design, so the correction runs as the break-glass `admin` user: set `clickhouse.admin.enabled=true`, then `kubectl exec` into the ClickHouse pod (admin is loopback-only by default) and run the statements there. The mutation is asynchronous and completes per replica, so both confirmations go through `clusterAllReplicas`:
>
> ```sql
> -- the mutation finished on every replica (expect no rows):
> SELECT hostName(), count() FROM clusterAllReplicas('otel', system.mutations)
> WHERE table = 'conversation_rollup_watermarks' AND NOT is_done;
>
> -- the service's rows are gone on every replica (expect 0 everywhere):
> SELECT hostName(), count()
> FROM clusterAllReplicas('otel', otel_traces.conversation_rollup_watermarks)
> WHERE service_name = '<svc>';
> ```
>
> Resuming early lets the writer re-read the stale cursor on a replica where the delete has not landed and re-publish it — the correction silently undone. A second way to reach that state without a writer bug is a `service_name` retired and later reused: the new agent inherits the retired one's cursor, and until corrected every publish regresses, so `max(published_at)` reads stale while the writer is healthy. Finally, the cursor and the turns are separate tables with independent replication queues, and a follower fetches parts concurrently — the small cursor part routinely lands ahead of a run's turns part — so on any replica the cursor can transiently assert completeness over turns not yet visible there. A reader that needs the exact guarantee does not infer it from a timestamp: it reads the cursor locally, then issues `SYSTEM SYNC REPLICA otel_traces.conversations_normalized LIGHTWEIGHT` (table-grantable), then reads the turns locally. The writer publishes the cursor only after its turns INSERT lands, so a sync taken after the cursor read waits out exactly those fetches. A wall-clock margin Δ on `now() − published_at` is a fast path, not a substitute. It is a heuristic bound, not a guarantee: the one-row-per-service cursor table replicates near-instantly while the turns table's fetch can lag minutes-to-hours on a replica restart or backlog, and no constant Δ covers that asymmetric case — a Δ gate passes it silently. Δ also cannot stand alone under this engine, because the merge keeps one row per `service_name` and deletes the older rows the gate would otherwise fall back to; at a publish cadence at or below Δ the trusted read finds nothing aged and holds forever. The margin is wall-clock, not the writer's settle window (the event-time lag the writer holds the cursor behind ingest): settle moves the cursor's value in event time but delays nothing about when parts replicate. It must also cover inter-node clock skew, since the comparison runs on the reader's clock against a value stamped on the writer's. `published_at` is the run's wall-clock birth time, evaluated once at insert and replicated with the row. It is provenance, not liveness: an idle run republishing the same watermark is dropped by block dedup and the stamp does not restamp (see 0023's `published_at` note) — liveness comes from the writer's run telemetry. Δ is the reader's constant, not a chart value, so it moves with the reader's release cadence rather than the install's upgrade cadence. "No row" keeps its meaning under this read — never published — but a service whose rows are all younger than Δ is held, not absent, and a reader must not collapse the two:
>
> ```sql
> SELECT service_name,
>        max(watermark)                                                        AS newest,
>        maxOrNullIf(watermark, published_at <= now64(9) - INTERVAL 60 SECOND) AS trusted
> FROM otel_traces.conversation_rollup_watermarks
> GROUP BY service_name
> -- service absent from the result -> never published: the reader starts from its own default floor
> -- trusted IS NULL                -> published but younger than the margin: hold and re-read after it
> -- else                           -> trusted is the cursor to use
> -- (a regressed publisher passes as trusted here — that state shows in max(published_at) reading
> --  stale, which this query does not select)
> -- (60s stands in for Δ, which the reader sizes from measured turns-part fetch times;
> --  `maxOrNullIf`, not `maxIf`: watermark is non-Nullable, so a filtered maxIf returns the
> --  epoch, not NULL, and the `trusted IS NULL` branch would never fire)
> ```
>
> Reading the cursor alone still cannot over-assert what the writer published. The writer-side rationale is documented with the writer.

## ClickHouse replication and Keeper

The chart deploys a single-shard ClickHouse cluster whose replica count is set by
`clickhouse.replicasCount` (default `2`), coordinated by a ClickHouse Keeper ensemble
(`keeper.replicasCount` voters, default `3`). Keeper is intrinsic to the clustered design —
it renders on every install, there is no keeper-less mode; a dev or small deployment just
sizes it down to one voter. The ClickHouse server is wired to Keeper via the CHI's
`zookeeper` configuration, and replicated tables register under a macro-based ZooKeeper
path (`default_replica_path: /clickhouse/tables/{cluster}/{shard}/{database}/{table}`)
rather than ClickHouse's built-in `{uuid}` default.

### Keeper sizing and scheduling

- **Voter count should be odd** (Raft quorum) and capped at the number of AZs with
  eligible nodes — 3 voters tolerate losing one; use `1` for dev. `minDomains` (below)
  requires one zone per voter, so odd is not license to go above the AZ count: 3 voters
  in 3 AZs is fine, but 5 voters in a 3-AZ region — which pre-4.3.0 just packed as
  2/2/1 — no longer schedules, and the excess stays `Pending` permanently (unless
  `keeper.zoneSpread.minDomains` opts down — see below).
- **Hard per-AZ spread:** the CHK pod template applies a `DoNotSchedule` topology spread on
  `topology.kubernetes.io/zone` with `minDomains` by default set to the voter count, so a
  3-voter ensemble demands schedulable nodes in three distinct zones. `minDomains` is what enforces
  it: `maxSkew: 1` alone would let all voters pack into a single eligible zone — a zone with
  no eligible node is not a zero-count domain, it is not a domain at all — so without it an
  under-zoned ensemble co-locates silently. A voter with no zone to land in stays `Pending`
  — expected on single-AZ or local clusters; set `keeper.replicasCount: 1` there. The spread
  is deliberately hard: packing two voters into one AZ would forfeit the ensemble's
  single-AZ-failure tolerance.
- **Reduced-HA opt-out for under-zoned clusters:** `keeper.zoneSpread.minDomains` lowers
  the zone floor below the voter count when the cluster simply doesn't have enough AZs —
  e.g. 3 voters with `minDomains: 2` on a 2-AZ cluster schedule 2+1 (`maxSkew: 1` still
  forces the flattest packing the zones allow, never 3+0, and the spread stays
  `DoNotSchedule`). Understand what is being traded away: **losing the AZ that holds 2 of
  the 3 voters drops the ensemble below quorum**, and ClickHouse turns readonly until that
  AZ recovers — whereas the default one-per-zone layout survives any single-AZ loss. Prefer
  a third zone whenever one exists; use the opt-out only when the topology genuinely can't
  provide one. Values outside `1..replicasCount` fail at render time.
- **One voter per node, always:** the CHK pod template also carries required pod
  anti-affinity on `kubernetes.io/hostname`, so no two voters share a node and a single
  node failure costs at most one voter. Anti-affinity, deliberately not a hostname
  topology spread: spread constraints enforce balance, not distinctness — once every
  eligible node holds a voter, a second voter on an occupied node is within `maxSkew: 1`
  and packs silently, whereas anti-affinity leaves it `Pending` until a voter-free node
  exists. Under the default zone spread the rule is implied (distinct zones ⇒ distinct
  nodes); under the opt-out it is what keeps the co-zoned voters apart — with 2+1 across
  two AZs, any single *node* failure still leaves a quorum of 2. The 2-voter AZ therefore
  needs (at least) two eligible nodes, or its second voter waits `Pending`.
- Keeper persists only coordination metadata (Raft log + snapshots), so its PVCs are small
  (`keeper.storageSize`, default `10Gi`) and a replaced voter re-syncs from the quorum.
- Pin voters to dedicated nodes with `keeper.nodeSelector` / `keeper.tolerations`, same
  pattern as ClickHouse (see [Node scheduling and workload isolation](#node-scheduling-and-workload-isolation)).

### Keeper network exposure and hardening

Keeper speaks the ZooKeeper protocol, which is **unauthenticated as deployed here**: any
pod that can reach the client port (2181) can read and write the entire coordination tree.
That is the standard production posture for Keeper/ZooKeeper ensembles — the ecosystem
convention (including the operator's own hardening guidance) is to secure Keeper by
network isolation rather than protocol-level auth — so the chart hardens the network
layer:

- **NetworkPolicy** (`keeper.networkPolicy.enabled`, default `true`): restricts Keeper
  ingress to the ClickHouse server pods and the operator on the client port, and to the
  Keeper voters themselves on the Raft port (9444). This is the chart's first
  `NetworkPolicy` object — note that policies only take effect on clusters with a
  NetworkPolicy-capable CNI (on EKS, the VPC CNI's network policy agent must be enabled);
  without one the object is inert, which is also why it's safe to ship enabled by default.
  Because an inert policy looks healthy in the API, `hack/verify-deployment-aws.sh` proves the
  deny with a negative probe: it connects to the Keeper client port from an unauthorized
  pod and requires the connection to time out. With `keeper.metrics.enabled`, a separate
  rule admits `keeper.metrics.networkPolicyFrom` to the metrics port (9363) only; see
  [Metrics endpoints](#metrics-endpoints).
- **Four-letter-word allowlist** (`keeper.fourLetterWordAllowList`, default
  `ruok,mntr,srvr,stat,conf`): Keeper's built-in default additionally serves
  cluster-affecting commands (e.g. `rcvr` force-recovery, `rqld` request-leadership) on
  that same unauthenticated port; the chart trims the list to the liveness probe's `ruok`
  plus read-only introspection. Keep `ruok` in any custom list — the operator's injected
  liveness probe depends on it.

Protocol-level auth (ZooKeeper digest ACLs) is deliberately not used: it is uncommon in
production Keeper deployments, has known friction with the operator's tooling, and the
credential would travel in cleartext anyway. If a future deployment needs
defense-in-depth on this port, the natural upgrade is Keeper TLS (`tcp_port_secure`),
which unlike digest ACLs has no retrofit penalty on existing znodes.

### High availability and the migration ordering

From chart `3.0.0` the default install is HA: the `sql/*.sql` table definitions are
path-less `Replicated*` engines, every DDL statement runs `ON CLUSTER '{cluster}'` (so the
single schema Job propagates schema to every replica via Keeper's distributed DDL queue),
and the ClickHouse pods carry the same hard per-zone topology spread as the Keeper voters —
`DoNotSchedule` with `minDomains` set to `clickhouse.replicasCount`, so the second replica
needs a schedulable node in a second zone or it stays `Pending`. `minDomains` is what makes
that unconditional: without it two replicas would silently pack into a single eligible zone
at install and a bound zonal PV would pin them there for good.

Fresh installs need no ceremony: both replicas create their tables at the same macro-based
ZooKeeper path and replicate from the first insert. Dev/small installs set
`clickhouse.replicasCount: 1` + `keeper.replicasCount: 1` — same engines, same DDL, sized
down; there is no single-instance engine mode.

Moving an existing single-replica install with pre-`3.0.0` (plain `MergeTree`) data to HA
is a two-apply sequence with a manual conversion in between. **Do not raise
`clickhouse.replicasCount` above 1 — and do not take the `3.0.0` upgrade without pinning it
at 1 — until the conversion has verified.** A second replica created against non-replicated
tables does not clone the existing data; it starts an independent, empty table lineage.

1. **Apply #1** (chart `2.3.x`): Keeper + the macro-based `default_replica_path` ship
   while `replicasCount` stays `1`. Both are inert for plain `MergeTree` tables — this
   apply only prepares the coordination layer the conversion assumes.
2. **Convert the existing tables in place** using ClickHouse's
   [`convert_to_replicated` flag-file mechanism](https://clickhouse.com/docs/engines/table-engines/mergetree-family/replication#converting-from-mergetree-to-replicatedmergetree)
   (requires ClickHouse ≥ 23.11 and an Atomic database; take a volume snapshot first).
   Verify every table reports `Replicated*` engines, `is_readonly = 0`, and the macro-based
   `zookeeper_path` in `system.replicas` before proceeding.
3. **Apply #2** (chart ≥ `3.0.0`, `replicasCount: 2`): the operator adds the second
   replica. Because the DDL is path-less and `default_replica_path` is macro-based, its
   `ON CLUSTER` `CREATE … IF NOT EXISTS` statements no-op on the converted replica and
   resolve to the same ZooKeeper path on the new one — it registers as a second replica
   and clones every part over the interserver port. The new pod reports not-Ready (the
   `/ready` probe below) only while its tables are readonly — the registration and
   metadata-attach phase of the clone. `is_readonly` clears once the fetch queue is
   populated, *before* the queued part fetches complete, so the pod can turn Ready while
   the historical backfill is still in flight; gate operational waits on
   `system.replicas` (`active_replicas = 2`, `queue_size` draining to 0), not on pod
   Ready.

The macro-based replica path is what makes step 3 safe: a converted table keeps its old
UUID while a freshly created replica gets a new one, so ClickHouse's default
`{uuid}`-based path would register them as two unrelated replicas that never sync.

### Writer-safe readiness (`/ready`)

A replica that loses its Keeper session keeps answering `/ping` with 200 while its
`Replicated*` tables are readonly (`/replicas_status` also stays 200 in ClickHouse 26.4) —
and INSERTs routed to it don't fail fast, they hang in `WaitForAsyncInsert` until timeout.
The chart therefore replaces the pod readiness probe with a custom `http_handlers`
endpoint, `/ready`, running `SELECT throwIf(count() > 0) FROM system.replicas WHERE
is_readonly`. It executes as a dedicated passwordless `probe` user — readonly profile,
config grants allowing `SELECT` on `system.replicas` plus `SHOW TABLES` on `otel_traces.*`
(row *visibility*: `system.replicas` only shows tables the querying user can see, so
without it the probe reads an empty table and can never fail) and nothing else —
unauthenticated to callers, like `/ping`. A readonly replica drops out of the Service
until it rejoins Keeper.

The probe is writer-safe, not read-complete. A replica joining the cluster is readonly —
and therefore not-Ready — only through its registration/metadata phase: `is_readonly`
clears once the replication queue is populated, *before* the queued part fetches run, so
a new replica can turn Ready (and serve reads) while its historical backfill is still in
flight. That is correct for writers — a queue-populated replica accepts INSERTs and
replicates them — but reads can hit a still-backfilling replica, so gate operational
waits on `system.replicas` (`queue_size` draining to 0), never on pod Ready.

Three consequences to be aware of: a not-Ready replica already counts as disrupted for
the operator's `maxUnavailable: 1` PDB, so a drain of the *healthy* replica's node is
refused while the other is readonly (correct, but it changes node-roll behavior);
`helm --wait` / `kubectl wait --for=condition=Ready` won't return while a pod is still
readonly; and if *every* replica is readonly at once — Keeper quorum loss, or in the
single-voter dev shape a Keeper outage outlasting the probe window (~30 s:
`failureThreshold: 3` × `periodSeconds: 10`) — the Service empties and *reads* are
blocked too, even though each replica's data is still locally SELECT-able. Pre-3.0.0
`/ping` readiness kept reads flowing in that state; trading read availability for
writer safety here is deliberate.

## Metrics endpoints

ClickHouse and Keeper can each serve native Prometheus metrics. Both are off by default,
because enabling one changes the installation spec and the operator rolls those pods. The
collector always serves its own telemetry. The chart doesn't pick a scraper, ship
`PodMonitor`s, or add scrape annotations; point whichever scraper the cluster runs at
these pod-IP targets:

| Component | Enable with | Target |
|-----------|-------------|--------|
| ClickHouse server | `clickhouse.metrics.enabled: true` | `<pod-ip>:9363/metrics` on each replica (container port `metrics`) |
| Keeper | `keeper.metrics.enabled: true` | `<pod-ip>:9363/metrics` on each voter (container port `metrics`) |
| OTel collector | always on | `<pod-ip>:8888/metrics` on each collector pod |

Scrape ClickHouse per pod, not through the `clickhouse-otel` Service: each replica
reports its own replication delay, queue, and merge state, and a Service would hand
each scrape to an arbitrary replica. Port 9363 is never added to that Service.

The ClickHouse endpoint serves the server's `system.metrics`, `system.events`, and
`system.asynchronous_metrics`, which include the replication health signals
(`ReplicasMaxAbsoluteDelay`, `ReplicasMaxQueueSize`, `ReadonlyReplica`) and free space
per disk. Per-table sizes and part counts are not included. The operator's own
metrics exporter already serves those as `chi_clickhouse_*` on port 8888 of the
operator pod, if you want them.

With `keeper.networkPolicy.enabled` (the default), Keeper metrics also require
`keeper.metrics.networkPolicyFrom`: the NetworkPolicy peers (pod and namespace selectors)
of your scraper. They are admitted to 9363 only, in a rule separate from the client
port, so a scraper never reaches 2181. The render fails if metrics are on with no peers
listed, since the policy would block every scrape. No NetworkPolicy restricts the
ClickHouse pods unless backups are enabled, and the backup policy already allows 9363.

How a scraper finds these pods depends on where its target-selection rule lives:

- **Rule on the scraper side** (Prometheus or an OTel `prometheus` receiver using
  Kubernetes discovery filtered by pod labels, or a Datadog check matched by container
  image): works as shipped. The scraper's config names the pods and the port.
- **Rule on the pod, as annotations** (the common `prometheus.io/scrape` convention used
  by the community Prometheus chart's default pod job, Datadog's Prometheus-annotation
  mode, or Datadog's own `ad.datadoghq.com/*` annotations): add the annotations your
  scraper reads through `clickhouse.podAnnotations`, `keeper.podAnnotations`, and the
  upstream `opentelemetry-collector.podAnnotations`, for example
  `prometheus.io/scrape: "true"` and `prometheus.io/port: "9363"` (`"8888"` for the
  collector). Changing pod annotations rolls those pods.
- **Prometheus Operator `PodMonitor`**: selects pods by label and needs a declared
  port. ClickHouse and Keeper declare theirs as `metrics` when enabled.

The collector's metrics port is not declared on its pod or Service, so a `PodMonitor`
for it needs `portNumber: 8888`. The upstream switch
`opentelemetry-collector.ports.metrics.enabled: true` declares it, but it also adds
8888 to the collector Service, which puts the collector's telemetry behind any load
balancer in front of that Service. Leave it off when the Service is exposed outside
the cluster.

## Prerequisites

- Helm 3
- A Kubernetes cluster, **1.30 or newer** (k3s for local dev, EKS for AWS, AKS for Azure, GKE for GCP) — the chart declares `kubeVersion: ">=1.30.0-0"`, the floor for the `minDomains` zone-spread field; an older cluster fails render.
- [cert-manager](https://cert-manager.io/) installed in the cluster (for TLS, enabled by default)
- [External Secrets Operator](https://external-secrets.io/) installed in the cluster
- A `SecretStore` or `ClusterSecretStore` configured to access your secrets backend (AWS Secrets Manager, Azure Key Vault, GCP Secret Manager, Fake provider for local dev, etc.)
- [trust-manager](https://cert-manager.io/docs/trust/trust-manager/) — for the Gateway path (`gateway.enabled`, azure or gke), which always renders a trust-manager `Bundle` for the Gateway→backend re-encrypt. The per-cloud Terraform module ([Azure](https://github.com/monte-carlo-data/terraform-azurerm-ao-data-platform) / [GCP](https://github.com/monte-carlo-data/terraform-google-ao-data-platform)) installs it; without it, apply fails with a CRD-not-found error.

The chart does not ship a default `llmWorker.image` — supply your own (`llmWorker.image.repository` / `llmWorker.image.tag`) or the `llm-worker` Deployment will not start. The public worker image is published as `montecarlodata/ao-llm-worker`.

## Local Development (k3s)

### 1. Create a k3d cluster

```bash
k3d cluster create ao-playground
```

ClickHouse and Keeper spread across zones and require a zone label on every node, even at
one replica. k3d nodes have none, so label them, or both pods stay `Pending`:

```bash
kubectl label nodes --all topology.kubernetes.io/zone=local-a
```

### 2. Install cert-manager

Internal TLS (collector↔ClickHouse) is always enabled and requires cert-manager:

```bash
helm repo add jetstack https://charts.jetstack.io
helm repo update
helm install cert-manager jetstack/cert-manager \
  --namespace cert-manager --create-namespace \
  --set crds.enabled=true \
  --wait
```

### 3. Install External Secrets Operator

```bash
helm repo add external-secrets https://charts.external-secrets.io
helm repo update
helm install external-secrets external-secrets/external-secrets \
  --namespace external-secrets --create-namespace \
  --set installCRDs=true \
  --wait
```

### 4. Create a Fake ClusterSecretStore

For local development, use the ESO Fake provider. The chart always provisions the `otel`,
`schema_owner`, `llm_worker`, and `monte_carlo` users, so seed a key for each (one shared
dev password is fine here):

```bash
CLICKHOUSE_PASSWORD="$(openssl rand -base64 16)"

kubectl apply -f - <<EOF
apiVersion: external-secrets.io/v1
kind: ClusterSecretStore
metadata:
  name: fake-secret-store
spec:
  provider:
    fake:
      data:
        - key: clickhouse-otel-password
          value: "${CLICKHOUSE_PASSWORD}"
          version: "v1"
        - key: clickhouse-schema-owner-password
          value: "${CLICKHOUSE_PASSWORD}"
          version: "v1"
        - key: clickhouse-llm-worker-password
          value: "${CLICKHOUSE_PASSWORD}"
          version: "v1"
        - key: clickhouse-monte-carlo-password
          value: "${CLICKHOUSE_PASSWORD}"
          version: "v1"
EOF
```

### 5. Build chart dependencies

```bash
helm dependency build charts/ao-data-platform/
```

### 6. Install the chart

Wire an `ExternalSecret` for each always-provisioned user at the Fake store, and point the
`llm-worker` at a worker image. (`readonly_user` and `admin` are off by default; enable and
wire them the same way under `clickhouse.readonlyUser` / `clickhouse.admin` if you need
them.) `clickhouse.replicasCount=1` + `keeper.replicasCount=1` size the cluster down to a
single replica and a single voter — the default 2 replicas + 3 voters carry hard per-zone
spreads that a local k3d cluster can't satisfy (the extra pods would sit `Pending`). Note
that with a single voter there is no Keeper quorum to fail over to: a Keeper pod outage
outlasting the readiness window (~30 s) turns the ClickHouse replica readonly and empties
the ClickHouse Service — reads included — until Keeper returns (see
[Writer-safe readiness](#writer-safe-readiness-ready)).

```bash
helm upgrade --install ao-data-platform charts/ao-data-platform/ -n montecarlo --create-namespace \
  --set clickhouse.replicasCount=1 \
  --set keeper.replicasCount=1 \
  --set clickhouse.otel.externalSecret.secretStoreRef.name=fake-secret-store \
  --set clickhouse.otel.externalSecret.remoteRef.key=clickhouse-otel-password \
  --set clickhouse.otel.externalSecret.remoteRef.version=v1 \
  --set clickhouse.schemaOwner.externalSecret.secretStoreRef.name=fake-secret-store \
  --set clickhouse.schemaOwner.externalSecret.remoteRef.key=clickhouse-schema-owner-password \
  --set clickhouse.schemaOwner.externalSecret.remoteRef.version=v1 \
  --set clickhouse.llmWorker.externalSecret.secretStoreRef.name=fake-secret-store \
  --set clickhouse.llmWorker.externalSecret.remoteRef.key=clickhouse-llm-worker-password \
  --set clickhouse.llmWorker.externalSecret.remoteRef.version=v1 \
  --set clickhouse.monteCarlo.externalSecret.secretStoreRef.name=fake-secret-store \
  --set clickhouse.monteCarlo.externalSecret.remoteRef.key=clickhouse-monte-carlo-password \
  --set clickhouse.monteCarlo.externalSecret.remoteRef.version=v1 \
  --set llmWorker.image.repository=montecarlodata/ao-llm-worker \
  --set llmWorker.image.tag=latest
```

### 7. Verify

```bash
# ClickHouse operator
kubectl get pods -n montecarlo -l app.kubernetes.io/name=altinity-clickhouse-operator

# ClickHouse instance
kubectl get chi -n montecarlo

# ClickHouse Keeper ensemble (all voters should be Running; a Pending voter usually
# means the per-AZ topology spread can't be satisfied — see the Keeper section above)
kubectl get chk -n montecarlo
kubectl get pods -n montecarlo -l clickhouse-keeper.altinity.com/chk

# Schema migration job
kubectl get jobs -n montecarlo

# OTel collector
kubectl get pods -n montecarlo -l app.kubernetes.io/name=opentelemetry-collector

# TLS certificates
kubectl get certificates -n montecarlo

# ExternalSecret status
kubectl get externalsecret -n montecarlo
```

## Deploying to AWS EKS

### Prerequisites

- [AWS Load Balancer Controller](https://kubernetes-sigs.github.io/aws-load-balancer-controller/) installed in the cluster
- Private subnets tagged with `kubernetes.io/role/internal-elb: 1`
- ACM certificates for the OTel Collector and ClickHouse DNS names
- [External Secrets Operator](https://external-secrets.io/) installed in the cluster
- A `ClusterSecretStore` configured for AWS Secrets Manager
- Secrets in AWS Secrets Manager for the ClickHouse user passwords — `otel`, `schema_owner`, `llm_worker`, `monte_carlo` (always), plus `readonly_user` / `admin` when enabled

Supply environment-specific configuration in your own values file (referred to below as
`my-values.yaml`) and pass it with `-f`. The chart ships only `values.yaml` (defaults); it
does not bundle environment overlays.

### 1. Configure the ExternalSecrets

Point an `ExternalSecret` for each always-provisioned user (`otel`, `schema_owner`,
`llm_worker`, `monte_carlo`) at your AWS Secrets Manager `ClusterSecretStore`. Each user's
`secretStoreRef.name` and `remoteRef.key` are required. (`readonly_user` and `admin` are off
by default — enable and wire them the same way under `clickhouse.readonlyUser` /
`clickhouse.admin` if needed.)

```yaml
clickhouse:
  otel:
    externalSecret:                                  # otel
      secretStoreRef: {name: aws-secretsmanager, kind: ClusterSecretStore}
      remoteRef: {key: ao/clickhouse-otel-password}  # AWS Secrets Manager secret name
  schemaOwner:
    externalSecret:
      secretStoreRef: {name: aws-secretsmanager, kind: ClusterSecretStore}
      remoteRef: {key: ao/clickhouse-schema-owner-password}
  llmWorker:
    externalSecret:
      secretStoreRef: {name: aws-secretsmanager, kind: ClusterSecretStore}
      remoteRef: {key: ao/clickhouse-llm-worker-password}
  monteCarlo:
    externalSecret:
      secretStoreRef: {name: aws-secretsmanager, kind: ClusterSecretStore}
      remoteRef: {key: ao/clickhouse-monte-carlo-password}
```

### 2. Configure ACM certificate ARNs

Set your ACM certificate ARNs for the OTel Collector and ClickHouse Services via the
`service.beta.kubernetes.io/aws-load-balancer-ssl-cert` annotation on each Service.

### 3. Configure DNS records

The chart uses [ExternalDNS](https://kubernetes-sigs.github.io/external-dns/) to create DNS
records for the NLBs. Set `clickhouse.hostname` and the
`external-dns.alpha.kubernetes.io/hostname` annotation on the OTel collector Service to your
desired DNS names.

### 4. Install the chart

```bash
helm dependency build charts/ao-data-platform/
helm upgrade --install ao-data-platform charts/ao-data-platform/ -n montecarlo --create-namespace \
  -f my-values.yaml
```

For a full post-deploy check, run `hack/verify-deployment-aws.sh -n <namespace> -r <region>` —
it verifies pods, ClickHouse, the OTel collector, certs, zone spread (replicas/voters in
enough distinct AZs — honoring `keeper.zoneSpread.minDomains` — and on distinct nodes), and the NLB/DNS endpoints.

## Deploying to Azure (AKS)

On Azure the chart exposes the collector and ClickHouse through the **managed AKS Gateway API**
(the application-routing add-on), terminating TLS at per-hostname HTTPS listeners and re-encrypting
to the in-cluster backends. This path is **opt-in** (`gateway.enabled=true`) and **disabled by
default**, so AWS and local installs are unaffected.

The Gateway's load balancer is **always internal** (private IP only) — the collector and ClickHouse
endpoints are never publicly reachable and are reached over private connectivity.

Because the Gateway is L7 HTTP(S), clients reach the backends over their HTTP interfaces only: the
collector takes **OTLP/HTTP on 4318** (no gRPC), and ClickHouse is reached over its **HTTPS interface
on port 8443** (not 443, and not the native TCP protocol on 9440) — so clients and DSNs should target
`https://<clickhouse-host>:8443`.

### Prerequisites

- An AKS cluster with the **application-routing add-on** enabled, providing the Gateway API CRDs
  and the `approuting-istio` GatewayClass (`gateway.className`)
- [cert-manager](https://cert-manager.io/) and [trust-manager](https://cert-manager.io/docs/trust/trust-manager/),
  with trust-manager's trust namespace set to the release namespace
- [External Secrets Operator](https://external-secrets.io/) with a `ClusterSecretStore` for Azure
  Key Vault (the ClickHouse user passwords)
- A Workload Identity for the cert-manager DNS-01 solver, with access to the DNS zone
- A DNS zone for the listener hostnames — Let's Encrypt validates via DNS-01 (DNS records, not
  endpoint reachability), so it issues publicly-trusted certs even though the endpoints are private.
  Point `gateway.otelHostname` / `gateway.clickhouseHostname` at the Gateway's private LB IP.

The companion [Azure Terraform module](https://github.com/monte-carlo-data/terraform-azurerm-ao-data-platform)
provisions all of the above (add-on, cert-manager, trust-manager,
ESO, Key Vault, Workload Identities) and renders the matching values; deploying the chart standalone
means reproducing those prerequisites yourself.

### Enabling the gateway

Supply environment-specific configuration in your own values file and pass it with `-f`:

```yaml
gateway:
  enabled: true
  provider: azure                         # required when gateway.enabled — "azure" or "gke"
  otelHostname: otel.<your-zone>          # resolves to the Gateway's private LB IP
  clickhouseHostname: clickhouse.<your-zone>
  tls:
    source: letsencrypt                   # only supported source
    letsencrypt:
      email: ""                           # optional ACME contact
      azureDNS:
        hostedZoneName: <your-zone>
        resourceGroupName: <dns-rg>
        subscriptionID: <subscription-id>
        managedIdentityClientID: <cert-manager-workload-identity-client-id>
```

```bash
helm dependency build charts/ao-data-platform/
helm upgrade --install ao-data-platform charts/ao-data-platform/ -n montecarlo --create-namespace \
  -f my-values.yaml
```

The Gateway always re-encrypts the Gateway→backend hop and **requires `tls.enabled=true`** — the
ClickHouse `https`/8443 listener only exists when TLS is enabled. This is enforced at render time, so
enabling the gateway with `tls.enabled=false` fails the render rather than breaking silently. Verify
with `kubectl get gateway,httproute,certificate -n montecarlo`.

For a full post-deploy check, run `hack/verify-deployment-azure.sh -n <namespace>` — it
auto-detects gateway vs internal-LB mode and verifies pods, ClickHouse, the OTel collector,
certs, zone spread (replicas/voters in enough distinct AZs — honoring `keeper.zoneSpread.minDomains` — and on distinct nodes), and (in gateway mode) the
Gateway/HTTPRoute/BackendTLSPolicy resources.

## Deploying to GCP (GKE)

On GKE the chart exposes the collector and ClickHouse through the **GKE Gateway API** using the
internal regional GatewayClass (`gke-l7-rilb`, derived from `gateway.provider`; override with `gateway.className`), terminating TLS at
per-hostname HTTPS listeners and re-encrypting to the in-cluster backends. Like the Azure path it
is **opt-in** (`gateway.enabled=true`, `gateway.provider=gke`) and **disabled by default**, so AWS
and local installs are unaffected.

The Gateway's load balancer is **always internal** (private IP only) — the collector and ClickHouse
endpoints are never publicly reachable and are reached over private connectivity.

As with Azure, clients reach the backends over their HTTP interfaces only: the collector takes
**OTLP/HTTP on 4318**, and ClickHouse over its **HTTPS interface on port 8443** — target
`https://<clickhouse-host>:8443`. Two GKE-specific pieces differ from Azure:

- **Source-range restriction** is a regional **Cloud Armor** policy attached to each backend via a
  `GCPBackendPolicy`, named by `gateway.gcpBackendSecurityPolicy` (not the Azure annotation). Leave
  it empty for no restriction. `gateway.allowedSourceRanges` is the Azure-only path and must stay
  empty on gke (enforced at render time).
- **Backend health checks** use a `HealthCheckPolicy` pointing at the collector's `:13133` health
  endpoint — otherwise the `appProtocol: HTTPS` backend marking makes GKE default to an
  HTTPS-on-serving-port probe that 404s the OTLP receiver.

### Prerequisites

- A GKE cluster with the **Gateway API** enabled and the internal regional GatewayClass
  `gke-l7-rilb` (derived from `gateway.provider=gke`; override with `gateway.className`)
- [cert-manager](https://cert-manager.io/) and [trust-manager](https://cert-manager.io/docs/trust/trust-manager/),
  with trust-manager's trust namespace set to the release namespace
- [External Secrets Operator](https://external-secrets.io/) with a `ClusterSecretStore` for GCP
  Secret Manager (the ClickHouse user passwords)
- **Workload Identity Federation** for the cert-manager DNS-01 solver, bound to the Cloud DNS zone
  (cert-manager uses ambient GKE Workload Identity — no service-account key)
- A **Cloud DNS** zone for the listener hostnames — Let's Encrypt validates via DNS-01 (DNS records,
  not endpoint reachability), so it issues publicly-trusted certs even though the endpoints are
  private. Point `gateway.otelHostname` / `gateway.clickhouseHostname` at the Gateway's private LB IP.

The companion [GCP Terraform module](https://github.com/monte-carlo-data/terraform-google-ao-data-platform)
provisions all of the above (Gateway API, cert-manager, trust-manager, ESO, Secret Manager, Cloud
Armor policy, Workload Identity Federation) and renders the matching values; deploying the chart
standalone means reproducing those prerequisites yourself.

### Enabling the gateway

Supply environment-specific configuration in your own values file and pass it with `-f`:

```yaml
gateway:
  enabled: true
  provider: gke                           # className defaults to gke-l7-rilb for gke
  otelHostname: otel.<your-zone>          # resolves to the Gateway's private LB IP
  clickhouseHostname: clickhouse.<your-zone>
  gcpBackendSecurityPolicy: <cloud-armor-policy-name>   # optional; empty = no source restriction
  tls:
    source: letsencrypt                   # only supported source
    letsencrypt:
      email: ""                           # optional ACME contact
      cloudDNS:
        project: <dns-project-id>         # project hosting the Cloud DNS zone
```

```bash
helm dependency build charts/ao-data-platform/
helm upgrade --install ao-data-platform charts/ao-data-platform/ -n montecarlo --create-namespace \
  -f my-values.yaml
```

As on Azure, the Gateway re-encrypts the Gateway→backend hop and **requires `tls.enabled=true`**;
enabling the gateway with `tls.enabled=false` fails the render. Verify with
`kubectl get gateway,httproute,certificate -n montecarlo`.

For a full post-deploy check, run `hack/verify-deployment-gcp.sh -n <namespace>` — it verifies
pods, ClickHouse, the OTel collector, certs, StorageClass, zone spread (replicas/voters in
enough distinct AZs — honoring `keeper.zoneSpread.minDomains` — and on distinct nodes), and the Gateway/HTTPRoute/BackendTLSPolicy + GCPBackendPolicy/HealthCheckPolicy
resources.

## CI / CD

CircleCI runs on every push:

- **Checks** — Helm lint, shell syntax and ShellCheck, chart-render checks, and the Python test suites (including the backup scheduler and live-test helper) on every branch and on `v*` tag pushes.
- **Publish (dev)** — `dev` branch pushes publish two pre-release artifacts to Docker Hub: `0.0.0-latest` (floating, overwritten every push) and `<chart-version>-dev.g<full-commit-sha>` (one exact version per commit).
- **Publish (release)** — `v*` git tag pushes on `main`-ancestor commits publish the numbered version to Docker Hub.

### Schema SQL

Monte Carlo maintains the schema and its per-table grants outside this repository. The files in `charts/ao-data-platform/sql/` are a generated copy: the SQL files and `grants.yaml`. Don't edit, add or remove them here. To propose a change, open an issue that describes it instead of a PR that edits these files.

A schema change arrives as a new file. The schema job re-runs every file on each install and upgrade. Before it starts, it checks every ClickHouse replica. The job stops if it cannot check a replica or if anything other than a plain view already uses the name `otel_traces.spans`. If the job reports a conflicting table, preserve its data and resolve the name conflict before retrying.

`CREATE … IF NOT EXISTS` skips objects that already exist, so editing one would only change fresh installs. When a new file sets a materialized view's `SELECT` with `MODIFY QUERY`, the earlier file's statement is emptied and its comments are kept. A plain view's `SELECT` changes with `CREATE OR REPLACE VIEW` in a new file, which swaps the view in place on every run; the file that created the view stays as it is. Only the current replacement stays live; a later replacement empties the earlier replacement's statement and keeps its comments.

`sql/MANIFEST.sha256` records each file's checksum, and the lint job fails when a file differs from it, is missing, or isn't listed. A second lint step re-checks the schema rules on the shipped files: every DDL statement runs `ON CLUSTER '{cluster}'`, every table uses a path-less `Replicated*` engine, and each view has at most one live query replacement (`MODIFY QUERY` or `CREATE OR REPLACE VIEW`).

`sql/grants.yaml` lists the per-table grants of the `llm_worker` and `monte_carlo` users, and of `otel` (role `ingest`) when `clickhouse.otel.restrictGrants` is set. `templates/clickhouse-installation.yaml` renders them from the file, and the render fails if the file is missing, if it has a role other than `ingest`, `llm_worker` or `monte_carlo`, if a role is missing or empty, if a table name is invalid, or if a table has no privileges or an unknown one. Database-wide reads and server grants stay in the template.

A table and its grant can arrive separately. The schema job never drops a table, but the grants follow the installed release, so `helm rollback` to a release without a grant keeps the table and revokes the grant. A release that adds a grant says so in its upgrade note, with what a rollback below it does, as the 5.5.0 note does.

### Versioning

Two flows, by branch/tag:

- **Dev (continuous):** every push to `dev` publishes `<chart-version>-dev.g<full-commit-sha>`, using `version:` from `Chart.yaml` (for example, `5.2.0-dev.g<full-commit-sha>`). Pin that exact version for testing and rollback. The Terraform module compares only the numeric `major.minor.patch` part: `5.2.0-dev.g<sha>` meets a `5.2.0` feature minimum, while `5.1.0-dev.g<sha>` does not. It does not use prerelease ordering for this feature check. CI also keeps publishing `0.0.0-latest` for existing consumers, but it changes on every push and does not satisfy the module's backup-version checks.
- **Release (tag-driven):** to cut a release, push a `v<semver>` git tag (e.g. `v1.5.0`). CI strips the leading `v` and publishes that version. Tags on commits that are not ancestors of `origin/main` are refused at the start of the publish job. `main` branch pushes alone (without a tag) do not publish anything.

Dev publishing appends the commit suffix without editing `Chart.yaml`; its base
version must be a release number such as `5.2.0`. Run
`bash hack/dev-chart-version.sh` to print the exact version for the current commit
without building or publishing anything. Other branches and PRs run checks only
unless publishing is explicitly requested as described below. For tagged releases,
CI enforces that `Chart.yaml` `version:` matches the
tag (minus the leading `v`) — bump `Chart.yaml` and merge to `main` before pushing
the `v<semver>` tag, or the publish job will refuse.

To publish a reviewed PR branch for testing, run a new CircleCI pipeline on that
branch with the boolean parameter `publish_dev_chart` set to `true`. In the UI,
select the PR's branch in **Run pipeline** and add that parameter. Through the
project's API v2 trigger endpoint, use a body such as:

```json
{"branch": "your-reviewed-pr-branch", "parameters": {"publish_dev_chart": true}}
```

The `publish-branch-chart` workflow runs the full lint/tests job before publishing
only that commit's version with the existing Docker publishing context. It does
not update `dev`, `main`, a release tag, or `0.0.0-latest`; `main`, `dev`, and tag
triggers are excluded from this manual workflow. Confirm the pipeline's commit
matches the reviewed PR head before using its chart. The parameter defaults to
`false`, so ordinary PR pushes do not publish.
CircleCI's parameter documentation:
https://circleci.com/docs/guides/orchestrate/selecting-a-workflow-to-run-using-pipeline-parameters/

### Publishing

The chart is published as an OCI artifact to Docker Hub:

```
oci://registry-1.docker.io/montecarlodata/ao-data-platform
```

CI authenticates to Docker Hub with a scoped access token (`DOCKER_LOGIN` / `DOCKER_PASSWORD`) supplied by a publish-only CircleCI context that is not exposed to forked-PR builds.

Pull a published version directly:

```bash
helm pull oci://registry-1.docker.io/montecarlodata/ao-data-platform --version 2.1.0
```

## ClickHouse user model

The chart provisions a separate ClickHouse user per access path with the grants listed below. Privileges are enforced
declaratively via config-level grants in the `ClickHouseInstallation` (no SQL-RBAC bootstrap). The
materialized views run under `schema_owner` as their `DEFINER`, so the ingest user needs no access
to the normalized target tables. The stock `default` superuser is removed.

| User | Reads | Writes | Used by | Provisioned |
|------|-------|--------|---------|-------------|
| `schema_owner` | `otel_traces.*`, cluster and host names in `system.clusters` | full DDL on `otel_traces.*`, `ALTER` on 7 system-log tables², `SYSTEM FLUSH LOGS`, `CLUSTER` on `*.*`³ | schema-migration Job; the MV `DEFINER` | always |
| `otel` | full read (`restrictGrants=false`, default); `—` when `restrictGrants=true` | `INSERT` on `otel_traces.otel_traces` when `clickhouse.otel.restrictGrants=true` (otherwise unrestricted) | OTel collector | always |
| `llm_worker`⁵ | `llm_batches`/`llm_inputs`/`llm_results`/`llm_worker_info` | `INSERT` on `llm_batches`/`llm_results`/`llm_worker_info` | llm-worker Deployment | always |
| `monte_carlo` | reader bundle¹, `READ ON REMOTE`⁴, `SYSTEM SYNC REPLICA` on `conversations_normalized` | `INSERT` on `llm_inputs`/`llm_batches`/`conversation_eval_scores`/`span_eval_scores`/`trajectory_trigger_ledger`/`conversation_cluster_assignments`/`conversations_normalized`/`conversation_rollup_watermarks`/`agent_feedback`/`agent_turn_links`/`agent_query_attribution`/`agent_query_attribution_watermark` | Monte Carlo (data-source monitoring + agent observability, incl. the conversation rollup writer) | always |
| `probe` | `system.replicas` + table visibility (`SHOW TABLES` on `otel_traces.*`; no data reads) | — (`readonly=2` profile) | the `/ready` readiness handler (see [Writer-safe readiness](#writer-safe-readiness-ready)) | always (passwordless; no ExternalSecret) |
| `readonly_user` | reader bundle¹ | — (`readonly=2`, so JDBC `SET` works) | humans / MCP / JDBC clients | `clickhouse.readonlyUser.enabled=true` |
| `backup` | `SELECT ON system.*` (including all users' query log text); `SHOW TABLES` / `SHOW DATABASES` on `otel_traces.*` | `BACKUP` on `otel_traces.*`; no restore or table changes | backup container over loopback only | `clickhouse.backup.enabled=true` |
| `backup_probe` | `SELECT ON system.replicas`; `SHOW TABLES` / `SHOW DATABASES` on `otel_traces.*`; no table data | — | scheduled backup Job, to check whether a replica has caught up | `clickhouse.backup.enabled=true` |
| `admin` | all | all + user management + `SYSTEM` | break-glass DBA (not service-to-service; loopback-only by default) | `clickhouse.admin.enabled=true` |

¹ **reader bundle** = `SELECT` on `otel_traces.*`, `system.tables/parts/query_log`,
`system.numbers`, and `information_schema.*` — the metadata reads JDBC/MCP clients and Monte Carlo
monitoring need, plus `system.numbers` for time-bucket / gap-fill queries (e.g. the trace
time-series). Shared by `monte_carlo` and `readonly_user`.

² **7 system-log tables** = `ALTER` on exactly `system.query_log`, `system.query_thread_log`,
`system.query_views_log`, `system.part_log`, `system.trace_log`, `system.metric_log`, and
`system.text_log` — the log tables whose TTLs the schema Job manages. The grant is *not* `system.*`;
it is scoped to these seven so it cannot touch system tables the Job never modifies.

³ **`CLUSTER`** — every statement the schema Job runs is `ON CLUSTER '{cluster}'`, and ClickHouse
gates ON CLUSTER queries behind the `CLUSTER` privilege
(`on_cluster_queries_require_cluster_grant` is on by default in this ClickHouse line). The
privilege is irreducibly global; it cannot be scoped below `*.*`.

⁴ **`READ ON REMOTE`** — gates `clusterAllReplicas`, which the rollup writer's correctness-bearing
reads (the ledger anti-join, the cursor read, the duplicate assertion) go through. It takes no
object clause — the `ON *.*` form is a syntax error on this ClickHouse line — so it is global by
construction and the broadest grant in the release; the per-caller network ACL in `values.yaml` is
what scopes who can wield it. `SYSTEM SYNC REPLICA` backs the exact-guarantee read in the
watermark note above.

⁵ **`llm_worker` grants pick the worker's databases** — an llm-worker from 6.3.0 on serves
every database where this user can see `llm_batches`, and ignores `CH_DATABASE`. The chart grants
it only `otel_traces` tables, so it serves `otel_traces` alone; a grant on another database that
holds `llm_batches` would add that database to the worker.

Each password-backed database user has an ExternalSecret sourcing its password from your secret store
(see the per-user `*.externalSecret` values below). Backup and probe users have separate
optional authentication files; their secret-store failures do not block the shared user bundle. Network *reachability* is typically restricted one layer
up at the load balancer; per-caller CH-user-level network scoping is handled separately.

`monte_carlo` can now write a source table (`conversations_normalized`, for the turn rollup), not
only derived annotations. A stray write from a leaked or misconfigured `monte_carlo` credential is
indistinguishable from a written turn except by its `written_by` marker, and it is not correctable
by re-writing: the table's engine has no version column, and the user holds no `ALTER` or `DROP`.
Correction runs as a user with `ALTER` (see the table above) via `ALTER … DELETE`, or the rows age
out with the TTL. That widening is a reason to tighten `clickhouse.monteCarlo.networksIp` off its
open default on real installs.

The `hack/verify-deployment-aws.sh`, `hack/verify-deployment-azure.sh`, and
`hack/verify-deployment-gcp.sh` scripts run their ClickHouse data checks as `readonly_user`, so
set `clickhouse.readonlyUser.enabled=true` to use them.

### ClickHouse credential rotation (chart 5.0.0+)

The chart renders the main database users' auth as `<auth_methods>` elements substituted
from a single ESO-assembled Secret (`ao-clickhouse-auth-methods`, mounted at
`/etc/clickhouse-server/secrets.d/auth-methods.xml/<secret>/auth.xml`). That element can hold
**two** valid passwords for a user at once, which is what makes rotation downtime-free: add the
new password while the old one still works, then retire the old one after every client has
re-read its credentials. The optional `backup` and `backup_probe` users use the same
two-password process in separate Secrets and separate XML user stores; a failed
backup Secret lookup does not freeze the main bundle. Their definitions live in
`templates/backup-external-secret.yaml`, outside the main user list. The backup
container keeps its database password until restart, so restart it before retiring
the old database password. The backup API has a separate
revision-controlled pod roll, described in [backup setup](docs/clickhouse-backups.md).

The secret-store layout is two secrets per user:

- **A** — the current password, at `clickhouse.<user>.externalSecret.remoteRef.key` (unchanged
  from earlier chart versions).
- **B** — the *previous* password, at `clickhouse.<user>.externalSecret.previousKey`. In steady
  state B holds the sentinel value `-` (a literal one-character dash — Secrets Manager rejects
  empty values), and the bundle template drops the `<previous>` method, leaving the user with
  exactly one password. `previousKey` unset (the default) is identical: single-method auth,
  byte-for-byte the same behavior as pre-5.0.0.

Password values are interpolated raw into the users XML the bundle carries, so they must not
contain `<`, `>`, `&`, or XML entity sequences — the rotation tooling generates 32-character
alphanumeric passwords.

A rotation is five steps, driven by the consuming Terraform module's rotation tooling.
Precondition: the B secret must already exist in Secrets Manager holding the sentinel `-`
*before* `previousKey` is set — one unresolved remoteRef fails the whole bundle sync.

1. Write the current A value into B (the old password stays valid).
2. Write the new password into A.
3. Wait for ESO to sync and for the kubelet to refresh the mounted Secret.
4. Issue `SYSTEM RELOAD CONFIG` on every ClickHouse pod — this applies the new passwords
   instantly and restartlessly.
5. After all clients have re-read their credentials (their connection cycle — restart or
   re-fetch), write the sentinel `-` into B and reload again; the old password is now rejected.

Two mechanics the spike established, worth internalizing:

- **A secret change alone does not reload the users config.** ClickHouse watches its
  substitution *sources*, and a Kubernetes Secret volume update swaps a symlink rather than the
  watched file — the server never notices. Step 4's explicit `SYSTEM RELOAD CONFIG` is what
  applies a rotated password (it is instant and drops no connections).
- **The first chart upgrade to 5.0.0 rolls ClickHouse pods once** (the pod template gains the
  auth-methods Secret mount). Every rotation after that is restartless.

Guardrails:

- **Never roll the chart back between rotation start and cleanup.** A rollback re-mounts the
  pre-rotation state, where the old password is already gone — any client that has not yet
  re-read its credentials loses access instantly.
- **Never edit the fragment's `include_from` path on a running cluster.** A missing
  `include_from` file at container start is fatal to ClickHouse (crash loop). Real chart
  upgrades are safe — pod template and ConfigMap change together — but hand-editing the mounted
  fragment's include target on a live cluster is not.

The bundle's store defaults to the `otel` user's store when
`clickhouse.authMethods.externalSecret.secretStoreRef` is unset, so consumers that configure
only the per-user blocks still get a working bundle.

### Upgrading to 5.0.0 — users leave the CHI `users:` spec

5.0.0 moves the ClickHouse SQL users out of the operator's `users:` spec entirely: networks,
grants, profile, and auth now live in the static `users.d` fragment described above. The
operator injects a `password_sha256_hex` for any password-less `users:` spec entry, which
ClickHouse rejects alongside `<auth_methods>` — defining the users wholly in the fragment is
the only shape that supports dual auth.

For direct chart consumers there are **no new required values** — the same
`clickhouse.<user>.externalSecret` blocks source the same passwords, and the new
`ao-clickhouse-auth-methods` ExternalSecret is rendered from them. The upgrade does add the
auth-methods Secret mount, which rolls ClickHouse once. Consumers who patched the CHI `users:`
spec or relied on the operator rendering these users must move their changes into the fragment.

Two bundle couplings: the bundle ExternalSecret has a single `secretStoreRef` (defaulting to
`otel`'s), so every user's remoteRef key must be reachable from that one store — consumers who
split users across stores break at upgrade. And ESO syncs the bundle's `data:` entries as a
unit, so one unresolved remoteRef stalls the bundle for ALL users.

### Upgrading an existing install (1.x → 2.0.0)

Chart `2.0.0` is a **breaking major release**. Running `helm upgrade` from a 1.x single-user
install without the steps below will error immediately — complete them first.

#### 1. Update your values file — renamed keys

Per-user value keys were reorganised so every user is a cohesive sub-map whose key mirrors its
ClickHouse username. Update any existing values file or `--set` overrides:

| Old key (1.x) | New key (2.0.0) |
|---|---|
| `clickhouse.otelSecret` | `clickhouse.otel.secret` |
| `clickhouse.otelNetworksIp` | `clickhouse.otel.networksIp` |
| `clickhouse.externalSecret.*` | `clickhouse.otel.externalSecret.*` |
| `clickhouse.llmWorkerUser.*` | `clickhouse.llmWorker.*` |
| `clickhouse.monteCarloUser.*` | `clickhouse.monteCarlo.*` |
| `clickhouse.adminUser.*` | `clickhouse.admin.*` |

(`clickhouse.otel`, `clickhouse.schemaOwner`, and `clickhouse.readonlyUser` are unchanged — each
already matches its SQL username `otel` / `schema_owner` / `readonly_user`.)

Example (AWS Secrets Manager):

```yaml
clickhouse:
  otel:
    externalSecret:
      secretStoreRef: {name: aws-secretsmanager, kind: ClusterSecretStore}
      remoteRef: {key: ao/clickhouse-otel-password}
```

#### 2. Provision secrets and wire ExternalSecrets for the new users

2.0.0 always provisions four users: `otel`, `schema_owner`, `llm_worker`, and `monte_carlo`. Create
secrets in your backend for each and add their ExternalSecret blocks to your values file
(see the "Configure the ExternalSecrets" step in the EKS walkthrough above for the full shape).

#### 3. Deploy Release A — backward-compatible

Set `clickhouse.otel.restrictGrants: false` (the default) and upgrade:

```bash
helm upgrade ao-data-platform oci://registry-1.docker.io/montecarlodata/ao-data-platform \
  --version 2.0.0 -n montecarlo -f my-values.yaml
```

The `0014` MV-DEFINER reparent migration runs automatically as part of the schema Job. At this
point all four users are live; `otel` still has unrestricted access so existing readers are
unaffected.

#### 4. Switch the Monte Carlo integration credential

In your Monte Carlo environment, update the ClickHouse data-source credential from the `otel` user
to the new `monte_carlo` user. Verify that dashboards and monitors are working before continuing.

#### 5. Deploy Release B — lock down `otel`

Once all external readers have moved to `monte_carlo`, set `restrictGrants: true` and redeploy:

```yaml
clickhouse:
  otel:
    restrictGrants: true
```

```bash
helm upgrade ao-data-platform oci://registry-1.docker.io/montecarlodata/ao-data-platform \
  --version 2.0.0 -n montecarlo -f my-values.yaml
```

`otel` is now INSERT-only. The upgrade is complete.

## Configuration

| Value | Default | Description |
|-------|---------|-------------|
| `clickhouse.replicasCount` | `2` | Number of ClickHouse replicas in the single-shard cluster. Default is the HA shape (hard per-zone spread; also sets `minDomains` on the zone constraint, so this value is a ceiling — it must not exceed the number of availability zones with eligible nodes, or the excess replicas stay `Pending` permanently instead of co-locating); set `1` for dev/single-AZ installs. On installs with pre-existing plain-`MergeTree` data, hold at `1` until the in-place conversion has verified — see [ClickHouse replication and Keeper](#clickhouse-replication-and-keeper). |
| `clickhouse.storageSize` | `100Gi` | PVC size for ClickHouse data. |
| `clickhouse.ttlDays` | `30` | Retention in days for the telemetry tables (raw traces, trace-id index, normalized spans, conversation turns) and their derived annotations (`conversation_eval_scores`, `span_eval_scores`, `conversation_cluster_assignments`, `trajectory_trigger_ledger`, `agent_feedback`, `agent_turn_links`, `code_agent_run_links`, `agent_query_attribution`). Re-applied on every install/upgrade via `ALTER TABLE … MODIFY TTL`. Does **not** govern the `llm_*` worker queue tables (they keep a fixed TTL) or the no-TTL control-state tables (`llm_worker_info`, `conversation_rollup_watermarks`, `agent_query_attribution_watermark`). See the telemetry-retention note above. |
| `clickhouse.nodeSelector` | `{}` | Node selector for the ClickHouse pod (wired into the CHI's `podTemplate`) |
| `clickhouse.tolerations` | `[]` | Tolerations for the ClickHouse pod (wired into the CHI's `podTemplate`) |
| `clickhouse.otel.secret` | `ao-clickhouse-otel-credentials` | Name of the K8s Secret (created by ESO) with a `password` key |
| `clickhouse.otel.networksIp` | `["0.0.0.0/0"]` | CIDR list allowed to authenticate as the `otel` user (default open). Reachability is typically restricted at the load balancer; per-caller CH-level scoping is handled separately. |
| `clickhouse.otel.restrictGrants` | `false` | When `true`, restrict `otel` to `INSERT` on `otel_traces.otel_traces` (least-privilege ingest). Leave `false` until external readers have been switched to `monte_carlo`. |
| `clickhouse.otel.externalSecret.secretStoreRef.name` | `""` | Name of the `SecretStore` or `ClusterSecretStore` to use (for the `otel` password) |
| `clickhouse.otel.externalSecret.secretStoreRef.kind` | `ClusterSecretStore` | Kind of the secret store reference |
| `clickhouse.otel.externalSecret.remoteRef.key` | `""` | Key in the external secrets backend |
| `clickhouse.otel.externalSecret.remoteRef.property` | `""` | Property within a JSON secret (optional) |
| `clickhouse.otel.externalSecret.remoteRef.version` | `""` | Version of the secret (required for Fake provider) |
| `clickhouse.otel.externalSecret.refreshInterval` | `1h` | How often ESO syncs the secret |
| `clickhouse.otel.externalSecret.previousKey` | `""` | Key holding this user's **previous** password, kept valid alongside the current one for the duration of a rotation (see [ClickHouse credential rotation](#clickhouse-credential-rotation-chart-500)). Empty (default) means single-method auth — exactly pre-5.0.0 behavior. The referenced secret holds the sentinel `-` in steady state. |
| `clickhouse.schemaOwner.secret` | `ao-clickhouse-schema-owner-credentials` | K8s Secret (ESO) for the always-provisioned `schema_owner` user. |
| `clickhouse.schemaOwner.networksIp` | `["0.0.0.0/0"]` | CIDRs allowed to authenticate as `schema_owner`. |
| `clickhouse.schemaOwner.externalSecret.*` | — | ExternalSecret config for `schema_owner` (same shape as `clickhouse.otel.externalSecret.*`). |
| `clickhouse.llmWorker.secret` | `ao-clickhouse-llm-worker-credentials` | K8s Secret (ESO) for the always-provisioned `llm_worker` user. |
| `clickhouse.llmWorker.networksIp` | `["0.0.0.0/0"]` | CIDRs allowed to authenticate as `llm_worker`. |
| `clickhouse.llmWorker.externalSecret.*` | — | ExternalSecret config for `llm_worker` (same shape as `clickhouse.otel.externalSecret.*`). |
| `clickhouse.monteCarlo.secret` | `ao-clickhouse-monte-carlo-credentials` | K8s Secret (ESO) for the always-provisioned `monte_carlo` user. |
| `clickhouse.monteCarlo.networksIp` | `["0.0.0.0/0"]` | CIDRs allowed to authenticate as `monte_carlo`. |
| `clickhouse.monteCarlo.externalSecret.*` | — | ExternalSecret config for `monte_carlo` (same shape as `clickhouse.otel.externalSecret.*`). |
| `clickhouse.admin.enabled` | `false` | When `true`, provision the gated `admin` break-glass superuser (full access + user management + `SYSTEM`) and its ExternalSecret. |
| `clickhouse.admin.secret` | `ao-clickhouse-admin-credentials` | K8s Secret (ESO) for `admin` (used when enabled). |
| `clickhouse.admin.networksIp` | `["127.0.0.1","::1"]` | CIDRs allowed to authenticate as `admin`. Defaults to loopback only, so `admin` is reachable only by exec-ing into the ClickHouse pod; override only if you need remote admin. |
| `clickhouse.admin.externalSecret.*` | — | ExternalSecret config for `admin` (same shape as `clickhouse.otel.externalSecret.*`). |
| `clickhouse.readonlyUser.enabled` | `false` | When `true`, the chart provisions a second SELECT-only ClickHouse user (`readonly_user`) with `readonly = 2` so standard JDBC clients (DataGrip etc.) can complete their handshake, the K8s Secret named by `clickhouse.readonlyUser.secret`, and a second ExternalSecret sourcing its password. |
| `clickhouse.readonlyUser.secret` | `ao-clickhouse-readonly-user-credentials` | Name of the K8s Secret (created by ESO) holding the readonly_user password under the `password` key. |
| `clickhouse.readonlyUser.networksIp` | `["0.0.0.0/0"]` | CIDRs allowed to authenticate as `readonly_user`. |
| `clickhouse.readonlyUser.externalSecret.secretStoreRef.name` | `""` | Name of the `SecretStore` or `ClusterSecretStore` for the readonly_user password (required when `readonlyUser.enabled = true`) |
| `clickhouse.readonlyUser.externalSecret.secretStoreRef.kind` | `ClusterSecretStore` | Kind of the readonly_user secret store reference |
| `clickhouse.readonlyUser.externalSecret.remoteRef.key` | `""` | Key in the external secrets backend holding the readonly_user password (required when `readonlyUser.enabled = true`) |
| `clickhouse.readonlyUser.externalSecret.remoteRef.property` | `""` | Property within a JSON secret (optional) |
| `clickhouse.readonlyUser.externalSecret.remoteRef.version` | `""` | Version of the readonly_user secret (required for Fake provider) |
| `clickhouse.readonlyUser.externalSecret.refreshInterval` | `1h` | How often ESO syncs the readonly_user secret |
| `clickhouse.readonlyUser.externalSecret.previousKey` | `""` | Previous-password key for `readonly_user` — same semantics as `clickhouse.otel.externalSecret.previousKey`. |
| `clickhouse.backup.enabled` | `false` | Install scheduled backups, the backup database user, and a container in every ClickHouse pod. Enabling rolls the pods; see [backup setup](docs/clickhouse-backups.md). |
| `clickhouse.backup.provider` | `aws` | Backup storage provider; only AWS is supported. |
| `clickhouse.backup.sidecar.image` | Official `altinity/clickhouse-backup:2.8.4` with its pinned digest | Mirrors must use a verified digest. 2.8.1 and 2.8.2 allow cleanup previews. 2.8.2 also supports S3 deletion. Only 2.8.4 supports database-disk deletion. Changing the image restarts ClickHouse pods. |
| `clickhouse.backup.aws.bucket` | `""` | Existing S3 backup bucket; required when enabled. |
| `clickhouse.backup.aws.region` | `""` | Bucket's AWS region; required when enabled. |
| `clickhouse.backup.aws.roleArn` | `""` | Existing IRSA role ARN; required when enabled. Both ClickHouse and the backup container use this role. |
| `clickhouse.backup.aws.path` | `clickhouse` | S3 prefix: native backup data uses `<path>/native/`, and the catalog uses `<path>/catalog/`. Neither prefix may have expiration of current object versions; expiry of older versions is a separate optional setting. |
| `clickhouse.backup.serviceAccount.name` | `clickhouse-backup` | Dedicated Kubernetes ServiceAccount created by the chart and named in the role's trust policy; cannot be `default`. |
| `clickhouse.backup.user.secret` | `ao-clickhouse-backup-credentials` | Kubernetes Secret created by External Secrets for the database password and backup configuration. This is separate from the API password Secret. |
| `clickhouse.backup.user.externalSecret.secretStoreRef.name` | `""` | Store for the backup database password; required when enabled. |
| `clickhouse.backup.user.externalSecret.secretStoreRef.kind` | `ClusterSecretStore` | Kind of the backup password store reference. |
| `clickhouse.backup.user.externalSecret.remoteRef.key` | `""` | External secret key holding the backup database password; required when enabled. |
| `clickhouse.backup.user.externalSecret.remoteRef.property` | `""` | Property within a JSON secret (optional). |
| `clickhouse.backup.user.externalSecret.remoteRef.version` | `""` | Version of the backup database secret (required for Fake provider). |
| `clickhouse.backup.user.externalSecret.refreshInterval` | `1h` | How often External Secrets syncs the backup database password and configuration. |
| `clickhouse.backup.user.externalSecret.previousKey` | `""` | Previous database-password key; follows `clickhouse.otel.externalSecret.previousKey`. Does not rotate the API password. |
| `clickhouse.backup.probe.secret` | `ao-clickhouse-backup-probe-credentials` | Separate Kubernetes Secret for the authenticated replica-freshness probe. Missing or empty credentials disable this user without blocking ClickHouse startup. |
| `clickhouse.backup.probe.networksIp` | `["0.0.0.0/0", "::/0"]` | Allowed source networks for the read-only freshness check; narrow to backup Job networks when known. |
| `clickhouse.backup.probe.externalSecret.*` | same shape as `backup.user.externalSecret.*` | Store reference, current and optional previous password keys, and refresh interval for `backup_probe`. Required when backups are enabled. |
| `clickhouse.backup.api.existingSecret` | `""` | Existing Secret containing separate API `password` and `revision` keys. Set exactly one of this value or `api.externalSecret`. |
| `clickhouse.backup.api.passwordRevision` | `""` | Required revision matching the API Secret. Changing it rolls ClickHouse pods; Jobs refuse to send credentials during mismatched revisions. See [API rotation](docs/clickhouse-backups.md#install-with-the-schedule-paused). |
| `clickhouse.backup.api.externalSecret` | Empty store/key, `1h` refresh | Set `secretStoreRef.name` and `remoteRef.key` to enable. Source JSON must contain both `password` and `revision`; leave `remoteRef.property` empty. |
| `clickhouse.backup.api.secret` | `""` | Target Secret name for the external API source; defaults to `<CHI>-backup-api`. |
| `clickhouse.backup.schedule.cron` | `0 */4 * * *` | UTC schedule. The first successful run each day is full; later runs use that full as their base. |
| `clickhouse.backup.schedule.suspend` | `false` | Pause new scheduled Jobs. Does not stop existing work or prevent the installation's pod roll; set `true` for initial setup. |
| `clickhouse.backup.schedule.timeoutSeconds` | `10800` | Scheduler wait limit in seconds, from 60 to 14400. The Kubernetes Job deadline adds 60 seconds plus the timeout for each enabled cleanup option. The tool separately uses a fixed four-hour timeout. Keep that total below the schedule interval, with time for startup and scheduling delays. Otherwise `Forbid` delays the next run; it is skipped if it cannot start within `schedule.startingDeadlineSeconds` (900 seconds by default). |
| `clickhouse.backup.schedule.maxReplicaDelaySeconds` | `5` | Largest replication delay allowed before backup, in seconds. Nonnegative integer. |
| `clickhouse.backup.schedule.freshnessRetrySeconds` | `30` | How long to retry a delayed copy before trying another, in seconds. Zero checks once. |
| `clickhouse.backup.schedule.startingDeadlineSeconds` | `900` | Latest allowed start after a missed scheduled time, in seconds. |
| `clickhouse.backup.schedule.image` | `python:3.12-slim-bookworm` with pinned digest | Backup Job runner image; changing it does not roll ClickHouse pods. |
| `clickhouse.backup.schedule.resources` | requests: `25m` CPU / `32Mi` memory; limit: `128Mi` memory | Backup Job resources. |
| `clickhouse.backup.cleanup.enabled` | `false` | Run S3 retention checks after a verified backup; starts in preview mode. Requires backups enabled; checks every configured ClickHouse copy, including single-copy clusters. |
| `clickhouse.backup.cleanup.dryRun` | `true` | Preview when `true`. Setting `false` permits deletion only with `daily-weekly` and the verified 2.8.4 or 2.8.2 image. |
| `clickhouse.backup.cleanup.retentionPolicy` | `daily-weekly` | Whole-set selection shared by preview and deletion. Explicit `count-and-age` remains preview-only and produces a different list. |
| `clickhouse.backup.cleanup.dailyDays` | `7` | Positive whole number. Keep sets with a backup from the latest N UTC dates; used only by `daily-weekly`. |
| `clickhouse.backup.cleanup.historyDays` | `30` | Whole number at least `dailyDays`. Keep one available day per older Monday-Sunday UTC week within this history; used only by `daily-weekly`. |
| `clickhouse.backup.cleanup.keepLast` | `2` | Integer >= 1. Count-and-age preview only: keep this many newest individual backups, plus every base they require. |
| `clickhouse.backup.cleanup.keepDays` | `0` | Integer >= 0. Count-and-age preview only: also keep backups inside this many days, plus their bases. Use `30` for a 30-day production window. Zero disables the age window; the defaults keep the newest two individual backups and any bases they need. |
| `clickhouse.backup.cleanup.timeoutSeconds` | `1800` | Integer >= 60. Total S3 cleanup time; the Job deadline adds it to `schedule.timeoutSeconds + 60` and any enabled local-cleanup timeout. With deletion enabled and a wait above 300 seconds, this must exceed that wait plus the required verification time, with room for earlier checks. Keep the combined deadline below the schedule interval; see [deletion time limits](docs/backup-cleanup.md#deletion-time-limits). |
| `clickhouse.backup.cleanup.deleteTimeoutSeconds` | `300` | Integer from 300 to 3600. Maximum wait for one S3 deletion only; local deletions retain their 300-second wait. Size this and the total cleanup allowance together using [deletion time limits](docs/backup-cleanup.md#deletion-time-limits). |
| `clickhouse.backup.localCleanup.enabled` | `false` | After a verified backup, check older database-disk records on every configured copy. Requires backups enabled. See [database-disk record cleanup](docs/backup-local-cleanup.md). |
| `clickhouse.backup.localCleanup.dryRun` | `true` | Preview by default. With Altinity 2.8.4, set to `false` to remove eligible local records while keeping completed S3 backups. Review a preview first. Independent of the S3 cleanup setting. |
| `clickhouse.backup.localCleanup.keepFullBackupDays` | `2` | Integer >= 2. Keep every full backup from this many latest distinct successful UTC dates, plus its incrementals. Unrelated backups and needed bases also stay. |
| `clickhouse.backup.localCleanup.timeoutSeconds` | `1800` | Integer >= 60. Added to the backup Job deadline when enabled, along with any S3-preview timeout. Keep the total below the schedule interval with room for startup. |
| `clickhouse.backup.sidecar.resources` | requests: `100m` CPU / `128Mi` memory; limit: `512Mi` memory | Backup container resources; changing these rolls ClickHouse pods. |
| `clickhouse.backup.sidecar.goMemoryLimit` | `400MiB` | Go's soft memory target for the backup container. Keep it below `clickhouse.backup.sidecar.resources.limits.memory`. |
| `clickhouse.backup.networkPolicy.additionalPorts` | `[]` | Extra TCP listeners allowed from all sources when backups are enabled. Port 7171 is reserved for backup Jobs and rejected here; requires NetworkPolicy enforcement. |
| `clickhouse.authMethods.secret` | `ao-clickhouse-auth-methods` | Name of the K8s Secret (created by ESO) holding the assembled auth-methods substitution file. |
| `clickhouse.authMethods.externalSecret.secretStoreRef.name` | `""` (→ `otel`'s) | Store for the bundle ExternalSecret; defaults to the `otel` user's store when empty. |
| `clickhouse.authMethods.externalSecret.secretStoreRef.kind` | `ClusterSecretStore` | Kind of the bundle's secret store reference. |
| `clickhouse.authMethods.externalSecret.refreshInterval` | `1h` | How often ESO re-syncs the bundle. |
| `clickhouse.metrics.enabled` | `false` | Serve native Prometheus metrics on port 9363 of each replica (not on the Service). Enabling rolls the ClickHouse pods. See [Metrics endpoints](#metrics-endpoints). |
| `clickhouse.podAnnotations` | `{}` | Extra annotations on the ClickHouse pods, e.g. scraper opt-in annotations. Merged with the backup revision annotation; keys under `backup.montecarlodata.com/` are chart-managed and fail the render. Changing them rolls the pods. |
| `clickhouse.hostname` | `""` | If set, adds `external-dns.alpha.kubernetes.io/hostname` annotation to the ClickHouse Service |
| `clickhouse.service.type` | `ClusterIP` | ClickHouse Service type (`ClusterIP`, `LoadBalancer`) |
| `clickhouse.service.annotations` | `{}` | Annotations on the ClickHouse Service (e.g. AWS NLB annotations) |
| `keeper.replicasCount` | `3` | Number of Keeper voters. Should be odd (Raft quorum) and must not exceed the number of availability zones with eligible nodes; 3 for production HA, `1` for dev/single-AZ clusters (the default 3 require nodes in three zones — see the Keeper section). Also sets `minDomains` on the voter zone spread (unless `keeper.zoneSpread.minDomains` opts down), so a count above the AZ ceiling leaves the excess voters `Pending` permanently rather than packing an AZ. |
| `keeper.zoneSpread.minDomains` | `null` | Minimum distinct zones the voters must occupy; `null` means `replicasCount` (one voter per zone). Setting it lower is an explicit reduced-HA opt-out for clusters with fewer AZs than voters — e.g. `2` schedules 3 voters as 2+1 across 2 AZs (never 3+0; the spread stays hard and voters still land on distinct nodes), but losing the 2-voter AZ drops the ensemble below quorum. Must be `1..replicasCount`; out-of-range values fail render. See [Keeper sizing and scheduling](#keeper-sizing-and-scheduling). |
| `keeper.image` | `clickhouse/clickhouse-keeper:26.4.3` | Keeper image; pinned to track the ClickHouse server release line. |
| `keeper.storageClass` | `""` | StorageClass for the Keeper PVCs (empty = cluster default). |
| `keeper.storageSize` | `10Gi` | PVC size per Keeper voter. Keeper stores only Raft log + snapshots, so a small volume is ample. |
| `keeper.resources` | `500m`/`1Gi` requests, `4Gi` memory limit | Resource requests/limits for the Keeper container. CPU limit deliberately omitted (Keeper is bursty on failover). |
| `keeper.nodeSelector` | `{}` | Node selector for the Keeper voters (wired into the CHK's pod template). |
| `keeper.tolerations` | `[]` | Tolerations for the Keeper voters (wired into the CHK's pod template). |
| `keeper.networkPolicy.enabled` | `true` | Ship a `NetworkPolicy` restricting Keeper ingress to the ClickHouse pods + operator (client port), Keeper peers (Raft), and, with metrics on, `keeper.metrics.networkPolicyFrom` (metrics port). Inert without a NetworkPolicy engine — see [Keeper network exposure and hardening](#keeper-network-exposure-and-hardening). |
| `keeper.metrics.enabled` | `false` | Serve native Prometheus metrics on port 9363 of each Keeper voter. Enabling rolls the Keeper pods. With `keeper.networkPolicy.enabled`, also requires `keeper.metrics.networkPolicyFrom`. |
| `keeper.metrics.networkPolicyFrom` | `[]` | NetworkPolicy peers (e.g. `namespaceSelector` + `podSelector`) admitted to Keeper's metrics port only, never the client port. Required when metrics and the NetworkPolicy are both on; the render fails otherwise. |
| `keeper.podAnnotations` | `{}` | Extra annotations on the Keeper pods, e.g. scraper opt-in annotations. Changing them rolls the pods. |
| `keeper.fourLetterWordAllowList` | `ruok,mntr,srvr,stat,conf` | Keeper four-letter-word commands served on the (unauthenticated) client port, trimmed from Keeper's broader built-in default. Must include `ruok` (liveness probe). Set `""` to fall back to Keeper's built-in default list. |
| `llmWorker.replicaCount` | `1` | Number of `llm-worker` pods — `0` or `1` only (the template rejects `>1`; the worker has no job-claim semantics, so concurrent copies would double-process batches). Set to `0` to pause the worker declaratively (survives `helm upgrade`, unlike a manual `kubectl scale`). A worker that reads `max_wait_seconds` closes out, as failed, batches that waited past their deadline and grace period during the pause (see the 6.3.0 upgrade note). |
| `llmWorker.image.repository` | `""` | Image repository for the `llm-worker` (required — e.g. `montecarlodata/ao-llm-worker`) |
| `llmWorker.image.tag` | `""` | Image tag for the `llm-worker` |
| `llmWorker.provider` | `bedrock` | LLM backend: `bedrock` (Claude on AWS Bedrock), `foundry` (Claude on Microsoft Foundry / Azure), or `vertex` (Claude on GCP Vertex AI). Selects `LLM_PROVIDER` and which provider-specific env the deployment renders. |
| `llmWorker.aws.region` | `us-east-1` | AWS region passed to the `llm-worker` (bedrock; block named `aws` for backward compatibility). |
| `llmWorker.foundry.resource` | `""` | Foundry resource name (required when `provider=foundry`). Auth is Entra ID via AKS Workload Identity. |
| `llmWorker.vertex.project` | `""` | GCP project id for Vertex (required when `provider=vertex`). Auth is ADC via GKE Workload Identity Federation. |
| `llmWorker.vertex.region` | `global` | Vertex location (`global` = the global endpoint). |
| `llmWorker.podLabels` | `{}` | Extra labels merged onto the `llm-worker` pod template (e.g. to opt the pod into an identity/admission webhook). |
| `opentelemetry-collector.service.type` | `ClusterIP` | OTel Collector Service type (`ClusterIP`, `LoadBalancer`) |
| `opentelemetry-collector.service.annotations` | `{}` | Annotations on the OTel Collector Service (e.g. AWS NLB, external-dns) |
| `collectorEndpointValidation.externalConfigVerified` | `false` | Required for an externally managed collector ConfigMap. Set to `true` only after checking both date-inference settings on every active ClickHouse exporter and restarting the collectors to load that configuration. Helm cannot inspect or restart pods for changes to an external ConfigMap. Recheck after every external change. |
| `tls.enabled` | `true` | Enable TLS between services (requires cert-manager) |
| `tls.certManager.createCA` | `true` | Create a self-signed CA; set to `false` if you have your own issuer |
| `tls.certManager.existingIssuerRef` | `{}` | Use an existing issuer instead of the generated CA (e.g. `{name: my-issuer, kind: ClusterIssuer}`) |
| `gateway.enabled` | `false` | Enable the internal Gateway API serving path (azure or gke — see `gateway.provider`). The Gateway's load balancer is always internal (private IP). See [Deploying to Azure (AKS)](#deploying-to-azure-aks) / [GCP (GKE)](#deploying-to-gcp-gke). |
| `gateway.provider` | `""` | Cloud that renders provider-specific Gateway resources: `azure` or `gke`. **Required when `gateway.enabled`** (no default). Selects the source-range mechanism and the cert-manager DNS-01 solver. |
| `gateway.className` | `""` | GatewayClass. Cloud-specific — derived from `gateway.provider` when empty (azure → `approuting-istio`, gke → `gke-l7-rilb`). Set only to override with a custom class. |
| `gateway.otelHostname` | `""` | Hostname for the OTel collector listener (required when `gateway.enabled`). Must resolve to the Gateway's private LB IP. |
| `gateway.clickhouseHostname` | `""` | Hostname for the ClickHouse listener (required when `gateway.enabled`). Must resolve to the Gateway's private LB IP. |
| `gateway.allowedSourceRanges` | `[]` | Azure source-range path: CIDRs allowed to reach the Gateway's internal load balancer (renders the `azure-allowed-ip-ranges` annotation). Empty = no restriction. Set only when `gateway.provider=azure`. |
| `gateway.gcpBackendSecurityPolicy` | `""` | GKE source-range path: name of a regional Cloud Armor policy attached to each backend via a `GCPBackendPolicy`. Empty = no restriction. Set only when `gateway.provider=gke` (mutually exclusive with `gateway.allowedSourceRanges`). |
| `gateway.tls.source` | `letsencrypt` | Listener cert source. Only `letsencrypt` is supported; Key Vault (BYO certs) is reserved for a future release. |
| `gateway.tls.letsencrypt.email` | `""` | ACME contact email (optional; omitted registers a contactless account). |
| `gateway.tls.letsencrypt.server` | `https://acme-v02.api.letsencrypt.org/directory` | ACME server URL (Let's Encrypt production). |
| `gateway.tls.letsencrypt.azureDNS.hostedZoneName` | `""` | DNS zone for the DNS-01 solver (required when `gateway.enabled`). |
| `gateway.tls.letsencrypt.azureDNS.resourceGroupName` | `""` | Resource group of the DNS zone (required when `gateway.enabled`). |
| `gateway.tls.letsencrypt.azureDNS.subscriptionID` | `""` | Subscription ID of the DNS zone (required when `gateway.enabled`). |
| `gateway.tls.letsencrypt.azureDNS.managedIdentityClientID` | `""` | cert-manager Workload Identity client ID for the DNS-01 solver (azure; required when `gateway.enabled` and `gateway.provider=azure`). |
| `gateway.tls.letsencrypt.cloudDNS.project` | `""` | GKE DNS-01 solver: project hosting the Cloud DNS zone (cert-manager uses ambient GKE Workload Identity, no key). Required when `gateway.enabled` and `gateway.provider=gke`. |

### Node scheduling and workload isolation

ClickHouse and the OTel collector should **not** run on the same node. Both carry
multi-GiB memory limits that together can exceed a single node's capacity, and the
collector sizes its `memory_limiter` against a fixed reference rather than the
node — co-scheduling them risks node-level OOM and correlated failure of both
workloads.

Through chart `1.2.x` the chart enforced this itself with a default
`requiredDuringSchedulingIgnoredDuringExecution` pod anti-affinity on the
collector. That hard rule was removed in `1.3.0`: on the common deployment shape
for this chart — a small cluster where ClickHouse's EBS PV is locked to a single
Availability Zone — the rule could become unsatisfiable after a node-group roll
and leave ClickHouse stuck `Pending` (its PV can't follow it to another AZ, and
the collector may be occupying the only node in CH's AZ).

**The chart no longer enforces separation by default.** Isolation is now expected
to come from node-group partitioning, which you wire via `clickhouse.nodeSelector`
and `clickhouse.tolerations`. The recommended pattern is a dedicated, tainted node
group for ClickHouse, with the collector left on the general pool:

```yaml
clickhouse:
  # Pin ClickHouse to its dedicated node group.
  nodeSelector:
    dedicated: clickhouse
  tolerations:
    - key: dedicated
      operator: Equal
      value: clickhouse
      effect: NoSchedule
```

With ClickHouse pinned (and tolerating) a dedicated node group and the collector
scheduling only on the general pool, the two workloads physically cannot land on
the same node, so no anti-affinity rule is needed.

The Keeper voters follow the same pattern via `keeper.nodeSelector` /
`keeper.tolerations` (e.g. a `dedicated: keeper` node group). Their one-voter-per-AZ
topology spread is built into the CHK pod template — the node groups you pin them to
must span the required zones; `keeper.zoneSpread.minDomains` is the only knob, and it
only lowers the zone floor (see [Keeper sizing and scheduling](#keeper-sizing-and-scheduling)).

If you are not partitioning nodes, either set `clickhouse.nodeSelector` +
`clickhouse.tolerations` to target your own dedicated node group, or restore
collector-side separation by overriding `opentelemetry-collector.affinity` with a
pod anti-affinity rule of your own (`preferred…` avoids the single-AZ deadlock that
motivated removing the default):

```yaml
opentelemetry-collector:
  affinity:
    podAntiAffinity:
      preferredDuringSchedulingIgnoredDuringExecution:
        - weight: 100
          podAffinityTerm:
            labelSelector:
              matchLabels:
                clickhouse.altinity.com/app: chop
            topologyKey: kubernetes.io/hostname
```

## End-user identity

`spans_normalized.user_name` resolves end-user identity when queried, including for existing spans. It uses the first nonempty value from resource `user_name`, resource `snow.user.name`, span `montecarlo.user_name`, and span `user.id`. Missing identity is an empty string. The `spans` view exposes the same field. Installing this schema does not rewrite existing span data. A chart rollback retains the added column and view definition.

## Code-agent feedback

### Upgrading to 6.0.0

This is a breaking major release: custom collector endpoints that worked on
5.9.0 now need explicit date-inference settings, including endpoints copied from
the earlier port-9000 example. Externally managed ConfigMaps also require the
verification value below. Update those values before running the upgrade.

Queries that use the feedback columns `source`, `target_kind`, `target_id`, or
the `code_agent_run_links` table require chart 6.0.0 or later. Complete the
schema job on the store before enabling those readers. Running those queries
against 5.9.0 or an older chart fails on missing columns or tables.

1. Check application instrumentation and recent spans for ordinary spans named
   `user_feedback` or carrying `gen_ai.evaluation.name = user_feedback`. Both
   become reserved in 6.0.0. Before upgrading, rename ordinary spans using that
   name and remove or change that attribute value. Newly ingested spans with
   either value stay raw and are excluded from normal traces, conversations,
   trace time bounds, and run links. A child span carrying the attribute with no
   explicit feedback target can also record feedback for its own trace, even
   without a rating label. If its timestamp is later, it can replace earlier
   feedback for the same agent and trace.
   Feedback is extracted only from spans with `gen_ai.evaluation.name = user_feedback`
   and a valid target; a span with only the reserved name never produces feedback.
2. Check every active collector ClickHouse exporter's `endpoint` and
   `connection_params` before upgrading. Keep both settings shown below,
   including on port 9000 when TLS is disabled. `connection_params` replaces
   values for the same key in the endpoint. Its values must be the quoted string
   `"0"` in YAML; use `--set-string` rather than `--set` on the Helm command line.
   Endpoint query parameters must each be a single `0`. The chart rejects
   missing, enabled, repeated, or incorrectly typed effective settings. This includes
   `alternateConfig` and templated endpoints; other endpoint options are left
   unchanged. Query parameter names must be written without percent escapes.
   For an externally managed ConfigMap, Helm cannot inspect its contents:
   update and verify every active ClickHouse exporter yourself, explicitly
   restart its collector Deployment, DaemonSet, or StatefulSet, and wait for
   every replacement pod to become ready. Editing that ConfigMap or upgrading
   this chart does not trigger a collector restart. Then set
   `collectorEndpointValidation.externalConfigVerified=true` to confirm that
   check and restart. Setting this value does not change or verify the external
   ConfigMap; repeat the check and restart after later changes to it.
3. Upgrade the chart, then wait for the schema job and every collector pod to
   finish updating. Helm does not order those two operations. Old collector
   pods can still change date-looking run IDs while the rollout is in progress.
   Both run links and run-targeted feedback accept only IDs stored as strings;
   inferred dates and times stay raw rather than rating a different run.
4. Enable feedback after both operations finish. Use trace IDs for any run that
   started before they both finished, including a run that spans the upgrade.
   Those runs may have missing links; a later span does not recover links for
   their earlier traces. Runs started afterward can use their original run IDs.

To reduce the number of affected runs, first add both endpoint settings to the
currently installed chart and finish that collector rollout, then upgrade to
6.0.0. This is optional; it does not rebuild historical links. These checks
prevent new incorrect links, but do not change or remove links already stored.

The collector's ClickHouse endpoint sets `input_format_try_infer_dates=0` and
`input_format_try_infer_datetimes=0` on its connections.
Both settings are required to preserve the original text of date-looking run IDs,
including when one batch contains spans from different agents. Feedback sent in a
later batch can then match traces using the original ID. Keep both query parameters
when overriding `opentelemetry-collector.config.exporters.clickhouse.endpoint`,
or provide both as `"0"` in that exporter's `connection_params`. Changing the
chart-managed collector configuration restarts its pods, so the settings apply
to new connections. External ConfigMaps require the explicit restart described
above. Complete that rollout before sending feedback.

The chart also assigns the `otel` ClickHouse user a profile with both settings
at `0`. This protects new connections that leave the settings out, including
external collectors using that user. It does not update already-open collector
connections and does not override an explicit client value of `1`, so the
collector checks and restarts above are still required. The profile changes the
ClickHouse installation configuration; allow the operator to finish applying
that update before enabling feedback. Other database users keep their profiles.

For example, a custom TLS endpoint keeps
`?secure=true&input_format_try_infer_dates=0&input_format_try_infer_datetimes=0`.
Without TLS, use
`tcp://clickhouse-otel.<namespace>.svc.cluster.local:9000?input_format_try_infer_dates=0&input_format_try_infer_datetimes=0`.

This preserves the original text of date-looking strings in all new span,
resource, event, and link attributes. Numeric attributes and the declared
timestamp and duration columns keep their types. Existing stored values are
not rewritten; an ID already changed by date inference cannot be recovered
from its stored value alone. Rollback removes the chart-supplied profile defaults
and can restore the older inference behavior; explicit settings in retained
collector values or external ConfigMaps still apply. Stop sending feedback
before rolling back.

### Feedback spans

A span with `gen_ai.evaluation.name = user_feedback` carries the current rating,
categories, and comment for a trace. Name the span `user_feedback`. Supply either
`montecarlo.feedback.trace_id` (a nonzero 32-character hexadecimal trace ID) or
`montecarlo.feedback.run_id` (at most 256 UTF-8 bytes). A child feedback span can
omit both and use its own trace ID. A span with both targets, or a root span with
neither target, stays raw without extracting feedback.

Identify the rated agent with a nonempty string in `montecarlo.agent_name`.
If that attribute is absent or empty, the sending span's service name is used.
When feedback comes from a separate service, set `montecarlo.agent_name` to the
rated agent's name so readers can find it.

Each feedback span replaces the target's earlier state. The optional
`gen_ai.evaluation.score.label` accepts `positive`, `negative`, or `none`; `none`
clears the whole feedback state. An omitted label records no rating, even if an
earlier event had one. Labels are case-sensitive; other values leave the event
raw without extracting feedback. `gen_ai.evaluation.explanation` carries an
optional comment, and `montecarlo.feedback.categories` is an array of strings.
The extractor also accepts the JSON-array string produced by the collector.
Non-array values and malformed JSON become an empty list. The extractor drops
non-string and whitespace-only entries, skips whole entries longer than 128
UTF-8 bytes, and keeps the first 20 remaining entries. It preserves the text of
accepted entries.
Client span timestamps determine ordering and retention, so emitting clocks must
be accurate.

The span name `user_feedback` is reserved. A span with that name, or with
`gen_ai.evaluation.name = user_feedback`, is excluded from normal traces,
conversations, trace time bounds, and run links, even when its feedback attributes
are missing or invalid. Avoid both reserved values for ordinary application spans.

`agent_feedback` stores rating metadata and the exact raw-span location. Comment
text, user identity, and optional numeric scores stay in the raw span. Feedback
can arrive before its trace. Readers join targets when reading and choose the
newest event before applying rating filters. Direct trace targets do not need a
run link. Resolve the account's own store and match the exact agent service name
on every read; these tables are not a boundary between untrusted tenants.

The columns and run-link table below require chart 6.0.0 or later, with its schema
job completed. Queries using them fail on missing columns or tables in older
installs. Use `source` to distinguish the feedback writers. For `source = 'code'`,
`target_kind` specifies a trace or run ID. Cortex rows have `source = 'cortex'`;
their `request_id` identifies a turn and resolves through `agent_turn_links`.
Do not interpret a Cortex row's default `target_kind` as a code-agent run.
`target_id` currently equals `request_id` for both writers. Code readers use
`target_id`; `request_id` remains the existing column used to order the table.

`code_agent_run_links` combines ordinary spans carrying
`montecarlo.association_properties.run_id`. A run can map to several traces.
Links require a native string run ID and a span ingested after the run-link view
exists. Inferred dates and times are omitted because their original text cannot
be recovered reliably. No historical links are built. Use trace IDs for runs
that started before the schema job and collector rollout both completed, as
described in [Upgrading to 6.0.0](#upgrading-to-600).
Readers group by `(service_name, run_id, trace_id)` and read `min(first_seen)` and
`max(last_seen)` so results remain correct before background merges. Feedback
spans never extend these times. For string agent names, the name matches
normalized spans: `montecarlo.agent_name` takes precedence over the emitting
service name.
The `by_trace` projection also stores this compact mapping in trace order, so
page reads can find run IDs without scanning the agent's entire run history.
It adds a second copy of mapping data and rebuilds during aggregation merges.
Trace lookups should use `GROUP BY run_id, trace_id`: on ClickHouse 26.2 and
26.4.3, `SELECT DISTINCT` does not select this projection. The runtime test checks the
query plan and row-read limit against 100,000 mapping rows.

The feedback views run as `schema_owner`. The collector still inserts only into
the raw table. Malformed feedback stays raw and never becomes a normalized
trace. No historical span rewrite runs during upgrade.

The feedback table also accepts writes from the Cortex sync. Installing the chart
adds this dependency before any code feedback is sent. Rolling the chart back
keeps the feedback view, so that dependency remains. If ClickHouse rejects writes
to `agent_feedback`, that failure can reject ordinary raw trace inserts too,
including batches with no feedback. This happens, for example, when
unmerged data parts reach the table's insert limit. The collector retries failed
writes within its configured queue and retry limits; a prolonged failure can
exhaust those limits. The runtime test checks this failure and a successful retry
after the table accepts writes again.

Local SQL checks start and remove a disposable ClickHouse container with Keeper,
using the chart-default image and no host ports. They run replicated tables,
distributed schema changes, retention updates, and projection checks. Docker is
required; set `CLICKHOUSE_TEST_IMAGE` to test another supported image:

```sh
RUN_FEEDBACK_RUNTIME=1 python3 -m unittest discover -s hack/tests/runtime -p test_code_agent_feedback_runtime.py -v
```
