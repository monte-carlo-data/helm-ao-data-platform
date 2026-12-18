# Scheduled ClickHouse backups

The chart uses ClickHouse `26.4.3` and pins the official Altinity clickhouse-backup
`2.8.4` image by its published multi-platform digest.
https://github.com/Altinity/clickhouse-backup/tree/v2.8.4

A chart-supplied startup script waits for nonempty database and API passwords,
checks the API revision, and validates a private copy of the configuration with
the stock program before starting its server. The server keeps that checked
configuration and those passwords until it restarts. Missing credentials leave
the helper waiting, without making ClickHouse startup depend on the secret store.

Upgrading with backups disabled leaves ClickHouse unchanged. Enabling backups
adds a container to each ClickHouse pod and rolls the pods once, keeping the
existing data volumes. It also moves the pods to the backup AWS ServiceAccount,
so the ClickHouse server itself gains S3 access, and adds an ingress NetworkPolicy
that limits which ports callers may reach. Later changes to the backup container's
image or resources roll the ClickHouse pods again. A failed backup container makes
its whole pod NotReady and takes that replica out of client service, even if the
database is healthy. The backup container uses a `400MiB` Go memory target under
its default `512Mi` memory limit. Keep `clickhouse.backup.sidecar.goMemoryLimit`
below the container limit when changing either value.

With backups enabled, the chart sets global `s3.use_environment_credentials=0`.
For ordinary URL-based `s3()` table functions, S3-engine tables, and direct
`BACKUP ... TO S3(...)` or `RESTORE ... FROM S3(...)`, this disables credential lookup
through IRSA/web identity, environment variables, container credentials, SSO, and
instance metadata. Private S3 requests that depended on those sources now fail,
including requests that used a node's instance role before backups were enabled.
No chart value turns this setting off while backups are enabled.

Explicit access and secret keys still work. For `s3()` and S3-engine tables,
temporary credentials also need a session token. The `S3(...)` form used by native
`BACKUP`/`RESTORE` in ClickHouse `26.4.3` accepts a URL and optional
access and secret keys; it has no session-token argument. Public objects may
remain readable without credentials. ClickHouse `26.4.3` also still checks AWS
credential files when this setting is `0`, and named collections can enable their
own environment-credential lookup. The exact credential chain is in
https://github.com/ClickHouse/ClickHouse/blob/v26.4.3.37-stable/src/IO/S3/Credentials.cpp#L865-L1011
and the native backup arguments are in
https://github.com/ClickHouse/ClickHouse/blob/v26.4.3.37-stable/src/Backups/registerBackupEngineS3.cpp#L90-L99.

The `backups_s3` disk keeps its own setting at `1` so embedded backups can use the
AWS role. The `allowed_disk` list is server-wide: users with `BACKUP` on the
source tables can use `BACKUP ... TO Disk('backups_s3', ...)`. Restoring from that
disk requires the appropriate permissions to create objects or insert data;
`BACKUP` alone does not grant them. With the default
`clickhouse.otel.restrictGrants: false`, the ingestion user has broad permissions
and can use the disk. Set it to `true` to limit that user to inserts. Users allowed
to create tables, including `schema_owner`, can also define inline S3 disks with
their own `use_environment_credentials=1` and use the role. The global setting
does not restrict those disks. Restore permission checks are in
https://github.com/ClickHouse/ClickHouse/blob/v26.4.3.37-stable/src/Backups/RestorerFromBackup.cpp#L278-L364.

ClickHouse `26.7` adds `s3_allow_server_credentials_in_user_queries`, which defaults
to `false` and covers more SQL paths, including inline S3 disks. Keep the global
`s3.use_environment_credentials=0` after an image upgrade: a `compatibility`
setting can restore the older, permissive default for the new query setting,
while this server configuration does not depend on that default. See
https://github.com/ClickHouse/ClickHouse/blob/v26.7.1.1315-stable/src/Core/Settings.cpp#L4459-L4499.

The backup container runs as user and group `101` and must write to the shared
data volume. Enabling backups sets `fsGroup: 101` so that access works on a new
volume too. With `fsGroupChangePolicy: OnRootMismatch`, the first enable can still
walk existing files to update their permissions if the volume root's group and
permission bits do not match. Allow extra time for that first pod restart on a
large volume; a single-copy installation is unavailable while its pod restarts.
The exact behavior depends on the volume driver.

## Tracking-file format and upgrades

From chart 6.2.0, new backups use `s3.compression_format: tar` to group the small
tracking files that point to the native S3 data. The data stays in its existing
location. Grouping files cuts the number of reads during deletion. Chart 6.7.0
also changes the default backup image to Altinity 2.8.4, which deletes S3 files
in batches. Older directory backups still require more reads. Use the
[first-deletion procedure](backup-cleanup.md#measure-the-first-deletion)
to size the wait for both formats.

The scheduler, both cleanup options, and the copy-switch checker accept healthy
`directory, embedded` and `tar, embedded` entries. Existing directory backups
remain valid full-backup bases for new incrementals and are not rewritten.
Broken entries and other formats still fail the existing checks.

The backup container sets `S3_COMPRESSION_FORMAT=tar` so it uses the new
format even before the generated configuration Secret refreshes. Changing
the image or adding this setting restarts ClickHouse pods.

An explicit `clickhouse.backup.sidecar.image` setting overrides the new default.
If you use a mirror, copy the 2.8.4 image with the digest from `values.yaml`
and select it in step 3. If you keep 2.8.1 or 2.8.2, set `localCleanup.dryRun: true`
before upgrading. Chart 6.7.0 rejects local deletion with either older image,
even while paused. See [why the image matters](backup-local-cleanup.md).

1. Apply `clickhouse.backup.schedule.suspend: true` in a **separate deployment
   that keeps the current chart version and other settings unchanged**. With Helm,
   record the resulting paused revision from `helm history <release>`. This is
   the revision to return to if needed. This pause changes the CronJob without
   rolling the database pods.
2. Confirm no backup Job is active and every copy's backup API reports no running
   command using [the check below](#check-that-backup-work-has-stopped). A server-side
   backup, restore, or deletion can outlive its Job.
3. Upgrade with `clickhouse.backup.schedule.suspend: true` still set, and wait for
   all ClickHouse pods to finish rolling and become ready. Do not combine the
   initial pause with this version change: that would restart pods before step 2.
   A single-copy installation is unavailable while its pod restarts.
4. Check the backup image on every copy before resuming. Keep database-disk
   deletion in preview until every copy runs 2.8.4. Apply
   `clickhouse.backup.schedule.suspend: false` and confirm the next scheduled
   backup completes with `Format: tar, embedded.`

### Rolling back below 6.7.0

Returning to the 6.6.x default changes the backup image to 2.8.2 and restarts
the ClickHouse pods again. Pause in a separate deployment and repeat the
[idle check](#check-that-backup-work-has-stopped) before changing versions.

- With Helm, roll back to the **paused** revision recorded in step 1.
- With Terraform, keep `helm.clickhouse.backup.suspend = true` while applying
  the older chart. In that same change remove any explicit 2.8.4 override in
  `helm.clickhouse.backup.image` or select a digest the older chart accepts.
  Older charts reject 2.8.4.

Wait for every copy to be ready. Before resuming, set
`clickhouse.backup.localCleanup.dryRun: true`. A failed S3 listing on older
images can cause local cleanup to delete retained S3 data. Watch disk usage
while the local records accumulate.

Set `clickhouse.backup.cleanup.dryRun: true` too. Version 2.8.2 deletes S3
data one file at a time. A wait measured on 2.8.4 can expire while the older
software is still deleting, even if the backup Job succeeds. Before turning
S3 deletion back on, [measure a full deletion](backup-cleanup.md#measure-the-first-deletion)
on the older image and confirm it fits both the wait and the schedule.
For charts below 6.2.0 also follow the format rollback steps below.

### Rolling back below 6.2.0

Removing the environment setting rolls the ClickHouse pods again. First pause
in a separate deployment at the currently installed version, then run
[the idle check](#check-that-backup-work-has-stopped). With Helm, use
`helm rollback <release> <paused-old-chart-revision>` with the same context and
namespace: return to the paused revision recorded in upgrade step 1, not an
earlier revision that would resume the schedule. With Terraform, apply the older
chart version while keeping `suspend = true`. Wait for every copy to be ready.
The configuration Secret is the name set by `clickhouse.backup.user.secret`
(`ao-clickhouse-backup-credentials` by default); inspect only its `config.yml`
format setting, not its password fields. Confirm it has refreshed to
`s3.compression_format: none` before resuming the schedule. After resuming, verify
that the next backup completes with a `directory, embedded` entry. If a backup
container still writes tar, pause again, wait for all operations to finish, and
restart that container after the Secret refreshes; then resume and check again.

Backups can resume after rollback, possibly with an extra full backup that day
because the older scheduler skips a tar full when choosing its base. However,
**both S3 cleanup and database-disk record cleanup stop on every run while any tar
backup remains in the remote catalog. The Jobs still report success after a
verified backup.** This does not clear itself when those backups age: cleanup is
what removes them. Expect backups without cleanup until upgrading again to scripts
that accept both formats, and continue watching disk and S3 growth meanwhile.

The saved backups remain readable by the backup tool. Do not edit or remove raw
catalog files to make an older chart accept them. Deliberately deleting complete
backups through the backup tool is different: it discards those recovery points
and is not part of this rollback procedure.

### Check that backup work has stopped

Run from a terminal with Python 3 and `kubectl` access to the intended installation.
Set the context, namespace, ClickHouse installation name, and configured copy count:

```bash
export KUBE_CONTEXT="<your-context>" NAMESPACE="<release-namespace>"
export BACKUP_CHI="otel" BACKUP_COPIES="2"
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get cronjob "$BACKUP_CHI-backup"
kubectl --context "$KUBE_CONTEXT" -n "$NAMESPACE" get jobs
```

The CronJob must show `SUSPEND=True`. Wait for any scheduled or manually started
backup Job to finish, then query `/backup/actions` on **every** copy. Do not use
`/backup/status`: it shows only the last action. This read-only snippet discovers
each pod's API Secret, checks its password revision, and sends credentials through
stdin to `wget` inside the `clickhouse` container on `127.0.0.1:7171`. Credentials
are kept in a private temporary file in memory (`/dev/shm`) and removed after the
request; they are not printed or placed in process arguments. Run it while no
password rotation or other backup work is being started.

```bash
python3 <<'PY'
import base64, json, os, subprocess

k = ["kubectl", "--context", os.environ["KUBE_CONTEXT"], "-n", os.environ["NAMESPACE"]]
def read(*args):
    return json.loads(subprocess.check_output(k + ["get", *args, "-o", "json"], timeout=30))

request = '''set -eu
umask 077
auth_file=$(mktemp /dev/shm/backup-api.XXXXXX)
trap 'rm -f "$auth_file"' EXIT HUP INT TERM
cat >"$auth_file"
wget --config="$auth_file" --quiet --output-document=- --timeout=30 \\
  --tries=1 --max-redirect=0 --no-proxy http://127.0.0.1:7171/backup/actions
'''
pods = read("pods", "-l", "clickhouse.altinity.com/chi=" + os.environ["BACKUP_CHI"])["items"]
if len(pods) != int(os.environ["BACKUP_COPIES"]) or not pods:
    raise SystemExit("Expected copy count does not match; stop and check the pods.")
for pod in pods:
    name = pod["metadata"]["name"]
    secret = next(v["secret"]["secretName"] for v in pod["spec"]["volumes"]
                  if v["name"] == "backup-api-credentials")
    data = read("secret", secret)["data"]
    password = base64.b64decode(data["password"], validate=True)
    revision = base64.b64decode(data["revision"], validate=True).decode()
    if not password or not revision or revision != pod["metadata"]["annotations"].get(
            "backup.montecarlodata.com/password-revision"):
        raise SystemExit(name + ": password revision mismatch; no API request sent.")
    auth = base64.b64encode(b"backup:" + password).decode()
    result = subprocess.run(k + ["exec", "-i", name, "-c", "clickhouse", "--", "sh", "-c", request],
        input="header = Authorization: Basic " + auth + "\n", text=True,
        capture_output=True, timeout=45)
    if result.returncode:
        raise SystemExit(name + ": API request failed; do not treat this copy as idle.")
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if any(not isinstance(r, dict) or r.get("status") not in ("success", "error", "cancel") for r in rows):
        raise SystemExit(name + ": a command is running or its state is unknown; wait and check again.")
    print(name + ": idle")
PY
```

Proceed only when the Job check and every copy's API check succeed. `idle` means
no command is running; it does not mean earlier deletions succeeded. For an
unconfirmed deletion, also follow the checks in
[the first-deletion procedure](backup-cleanup.md#measure-the-first-deletion).

## AWS prerequisites

Create these before setting `clickhouse.backup.enabled: true`:

- An S3 bucket in the configured region. Both clients need access: ClickHouse writes
  data under `<path>/native/`, and clickhouse-backup writes its catalog under
  `<path>/catalog/`. The default `<path>` is `clickhouse`.
- An IAM role for service accounts (IRSA). The chart sets the
  `eks.amazonaws.com/role-arn` annotation; it does not configure EKS Pod Identity
  associations. The cluster must have its IAM OIDC provider and IRSA setup working.
  Trust `sts:AssumeRoleWithWebIdentity` from that provider with subject
  `system:serviceaccount:<namespace>:<serviceAccount.name>` and audience
  `sts.amazonaws.com`. Use the dedicated account, never `default`.
- Role permissions `s3:ListBucket` and `s3:GetBucketLocation` on the bucket, plus
  `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject`, and `s3:AbortMultipartUpload`
  on `<bucket-arn>/<path>/*`. A policy covering only one of the two subdirectories
  will fail. If restricting `ListBucket` by prefix, allow both subdirectories.
- For SSE-KMS encryption, `kms:GenerateDataKey` and `kms:Decrypt` on the bucket's
  encryption key, with a key policy that permits the role to use it.
- No lifecycle expiration of current object versions covering
  `<path>/native/` or `<path>/catalog/`. The chart cannot inspect or change bucket
  lifecycle rules; removing older files can break newer incremental backups.
- Separate database backup and freshness-probe passwords in your external secret
  store, with a working SecretStore or ClusterSecretStore that can read each key.
  Their ExternalSecrets and ClickHouse user definitions are separate from other
  database users; a failed lookup cannot stall those users' password updates.
- A separate API Secret in the release namespace containing `password` and
  `revision`, or `api.externalSecret` as described below. Set `api.passwordRevision`
  to that same revision. It is an identifier such as `1`, not a password.

Missing database backup credentials leave that user absent and the helper waiting;
missing probe credentials leave the probe user absent and cause backup Jobs to fail.
ClickHouse can still start in either case. Each separate user store has an
always-present empty `users.xml`; its optional Secret supplies the full user
definition at `users.d/auth.xml`. Empty credentials do not create passwordless users. After fixing Secret delivery, reload the database configuration
using your normal credential-change process and verify the users before resuming
backups. The helper itself waits for valid configuration, nonempty database/API
passwords, and a matching API revision.

The companion AWS Terraform module can provision the bucket, encryption key,
role, and credentials. Select a revision with `clickhouse_backup` support:
https://github.com/monte-carlo-data/terraform-aws-ao-data-platform

AWS IRSA setup:
https://docs.aws.amazon.com/eks/latest/userguide/iam-roles-for-service-accounts.html

## Install with the schedule paused

Example values (replace the placeholders):

```yaml
clickhouse:
  backup:
    enabled: true
    provider: aws
    aws:
      bucket: your-backup-bucket
      region: us-west-1
      roleArn: arn:aws:iam::123456789012:role/clickhouse-backup
      path: clickhouse
    serviceAccount:
      name: clickhouse-backup
    user:
      externalSecret:
        secretStoreRef:
          name: aws-secrets-manager
        remoteRef:
          key: your-cluster/clickhouse/backup-credentials
    probe:
      externalSecret:
        secretStoreRef:
          name: aws-secrets-manager
        remoteRef:
          key: your-cluster/clickhouse/backup-probe-credentials
    api:
      existingSecret: clickhouse-backup-api
      passwordRevision: "1"
    schedule:
      suspend: true
      cron: "0 */4 * * *"
      timeoutSeconds: 10800
```

`suspend: true` pauses the schedule only; it still installs the backup containers,
changes the ServiceAccount and network rules, and rolls the ClickHouse pods.
Verify that the password Secrets have synced, all replicas are healthy and caught
up, and the access checks below pass. Then set `schedule.suspend: false` through
your normal Helm or Terraform deployment and check the scheduled runs. Suspending
does not stop a Job or backup already running.

Use a separate generated API password. The database and probe passwords come
from their own ExternalSecrets. Their optional `previousKey` supports the chart's
two-password database rotation process. Pause Jobs and wait for active work to
finish before rotating the backup database password. Reload ClickHouse to accept
both passwords, restart the backup containers so they take a new configuration
snapshot, verify access, then retire the old password and resume Jobs. A database
configuration reload alone does not update the helper's saved password.

For API credentials managed by External Secrets, omit `existingSecret` and set
`api.externalSecret` with `secretStoreRef` and `remoteRef.key`. The external value
must be JSON containing both `password` and `revision`; leave `remoteRef.property`
empty so both fields come from the same version. The target Kubernetes Secret is
`otel-backup-api` by default; `api.secret` overrides the target name. Set `api.passwordRevision` to the source's revision. This avoids
labeling an old password with a new revision while the external store is syncing.

To rotate the API password, pause new scheduled Jobs and wait for active work to
finish. Update the password and revision together in the existing Secret or its
external source, then change `api.passwordRevision` in your deployment. The
annotation change makes the ClickHouse operator roll the pods; the helper starts
only when its mounted Secret matches that revision. Jobs check the Secret and all
replica pod annotations before sending credentials, so a mixed rollout fails the
Job without trying old or new passwords against mismatched helpers. Resume the
schedule after the roll and verify a backup. Suspending first also avoids failed
Jobs during this planned change; suspension does not stop work already running.

Use only dummy passwords for denied-access tests and never put credentials in
`?user=&pass=` URLs. The 2.8.1 and 2.8.2 backup APIs can log passwords on
failed sign-in. Altinity 2.8.4 removes passwords from these log messages.
The scheduler checks revisions before sending passwords. Keep backups paused
until all copies use the new revision. Restrict access to backup logs and the API.

Changing the password without changing its revision can pass the revision checks
but cause a `401` or `403` rejection. The scheduler stops on that rejection rather
than trying another copy or repeating the password. If you still use 2.8.1 or
2.8.2, the first rejected request may have logged the password. Restrict log
access and rotate the password using the paused procedure above.

Revision files must contain exactly the configured
value, without a trailing newline; use `printf '%s' '1'`, not `echo 1`, when
preparing a file for `api.existingSecret`.

## Operation and access

By default the job runs every four hours in UTC. The first successful run each
day makes a full backup; later runs save changes from that full backup. All
`otel_traces` tables are included, including new ones. The job tries replicas in
number order, starting with copy 0; a single-replica installation has no fallback.
Before selecting a source, the authenticated `backup_probe` user checks every
`otel_traces` replicated table: at most `schedule.maxReplicaDelaySeconds` of delay
(default 5 seconds), no read-only replicas or expired Keeper sessions, and no
missing replication records. Excess delay is retried for up to
`schedule.freshnessRetrySeconds` (default 30 seconds) before trying another copy.
Queued inserts alone do not disqualify a copy. A single-copy installation can
back up ordinary nonreplicated tables; an empty database still has nothing to
back up.
If no reachable replica passes, the Job fails without starting a backup. Services
publish NotReady addresses so a recovering replica's active backup remains visible;
that does not make it eligible to supply the next backup. Probe requests verify
ClickHouse's TLS certificate when `tls.enabled` is true.

Before an incremental on another copy, it downloads the full backup's small
metadata files. Database backup data stays in S3, encrypted by the bucket's
settings. No AWS access keys or KMS key material are stored in the chart.
If an earlier download left incomplete local files, the job checks another
healthy copy before submitting any work. If every healthy copy explicitly has
an incomplete base, it creates a replacement full backup. Later runs use that
new full. This can add one full backup's storage and runtime; a failed status
read alone never triggers it. Once a download or backup request is sent, the job
does not switch copies or resubmit it.

The NetworkPolicy permits port 7171 only from this release's backup Job pods in
the same namespace. A cluster with working NetworkPolicy enforcement is required;
other policies selecting these pods can also grant access. Backup operations
and status checks require the API password. Altinity 2.8.4 allows `/health`,
`/metrics` and `/debug/pprof/` without that password, so the chart disables
metrics and profiling on the backup port for this version. The health endpoint
returns only a status. ClickHouse and Keeper metrics on port 9363 are unchanged.

Selecting the ClickHouse pods also denies other ingress
unless a rule allows it: the chart preserves its database, replication, and
metrics ports. Those rules allow all sources, so with
`clickhouse.metrics.enabled` the Prometheus endpoint on 9363 is reachable from
any pod; see [Metrics endpoints](../README.md#metrics-endpoints). Add custom listener ports to
`clickhouse.backup.networkPolicy.additionalPorts`; these ports are open
to all sources; the chart rejects port 7171 in that list.

The loopback-only database user `backup` has `BACKUP`, `SHOW TABLES`, and
`SHOW DATABASES` on `otel_traces.*`, plus `SELECT ON system.*`. That last grant
includes all users' query log text, not just table metadata. It cannot restore
or change tables. The API password separately grants control over the backup
tool, including remote deletion. The separate `backup_probe` user has only
`SELECT ON system.replicas` and `SHOW TABLES` / `SHOW DATABASES` on `otel_traces.*`;
it cannot read table data or take backups. Its profile is read-only, and
`probe.networksIp` can restrict the allowed client networks. The Job can only get
the named ClickHouse pods, not list other pods, to check API revisions. It mounts only the public
ClickHouse CA certificate for the database probe.

The job waits for completion and checks the S3 catalog. If a submission response
is lost, it fails without sending another backup request or switching copies:
the first operation might still be running. Check the job and backup-container
logs before retrying; concurrent or automatic retries could duplicate work.
`schedule.timeoutSeconds` bounds the scheduler's wait (60 to 14400 seconds,
default 10800). Kubernetes separately sets the Job's `activeDeadlineSeconds` to
that value plus 60 seconds and the timeout for each enabled cleanup option:
`cleanup.timeoutSeconds` and `localCleanup.timeoutSeconds`.
These limits start from different events: scheduler
startup and Job start, respectively. The stock tool requires its own ClickHouse
timeout of four hours.
Ending the Job does not cancel server-side work; check for a running operation
before retrying. With `concurrencyPolicy: Forbid`, an unfinished Job delays the
next scheduled run. It can still start within the `startingDeadlineSeconds`
window (900 seconds, or 15 minutes, by default); after that the missed run is
skipped. Leave time between the timeout and the next run.
At the default four-hour interval, `timeoutSeconds` of 14340 or more leaves no
gap before the Job deadline reaches that interval even with cleanup disabled.
Include every enabled cleanup timeout in the total too. Allow time for startup and
scheduling delays as well. A successful empty operation-status response means
the backup process has lost the record, for example after a restart; the job
stops with an explanation rather than waiting until the deadline. Inspect the
selected copy before starting more work.

Before calling the installation complete, check a scheduled full and incremental
backup, an incremental on another replica based on the first replica's full where
applicable, and denied API access from an unrelated pod. Local tests do not prove
AWS permissions or network rules. Follow [the live backup test steps](verify-clickhouse-backups.md)
and record backup names and results in your change record. The copy-switch helper
requires exactly two replicas and an idle, unsuspended CronJob with schedule
`0 */4 * * *` in UTC; it does not support custom schedules.

## Optional retention previews (5.3.0+)

Enable `clickhouse.backup.cleanup.enabled` with explicit
`cleanup.retentionPolicy: count-and-age` to preview backups outside
`keepLast` and `keepDays` after each verified backup. It is disabled by
default. The report preserves every required base and unrelated remote backup.
Every configured copy must be available and report matching remote catalogs;
single-copy clusters are supported too. Known incomplete
local entries and scheduler-owned local files without remote backups are listed
separately; no files are removed. Other preview errors log
`Backup cleanup preview stopped:` and leave the successful backup Job successful.

This existing count-and-age policy remains preview-only. See
[backup cleanup](backup-cleanup.md) for the report and the separate whole-set
policy below. The Job deadline includes `cleanup.timeoutSeconds`, so allow time
for both backup and cleanup before the next scheduled run.

## Optional S3 deletion (5.8.0+)

`cleanup.retentionPolicy: daily-weekly` is the new chart default and selects
complete full-backup/incremental sets for both preview and deletion. The default windows keep daily sets from the latest seven UTC dates and
one available day per older UTC week through thirty dates. Start with
`cleanup.dryRun: true`. Explicitly setting it to `false` permits deletion after
a verified backup. Every copy must run the configured image, either
Altinity 2.8.4 or the previous verified 2.8.2 release.

The cleaner removes expired local records first while their S3 files still
exist, then removes the S3 backup. This also works when the separate local
cleanup already removed those records. Saved S3 object versions require their
own optional expiry rule to stop accumulating. See
[backup cleanup](backup-cleanup.md) for the exact retention rules, removal
checks, and tests to run before enabling deletion.

## Optional database-disk record cleanup (5.7.0+)

`clickhouse.backup.localCleanup` can remove older records from every database
disk after a verified backup, while keeping the completed backups in S3. It
is off by default. Chart 6.7.0 requires Altinity 2.8.4 for deletion.
Start with a preview. The default keeps the latest two
successful UTC full-backup days and all their incrementals. See
[database-disk record cleanup](backup-local-cleanup.md) for enabling removal,
reading its separate results, and recovering a backup after its local records
have been removed. This option does not enable S3 deletion.

## Current limitations

- **Cleanup is off by default.** Both built-in keep-counts remain zero. Without
  enabling the separate cleanup options, expect roughly one full backup's
  storage growth per day, plus incremental data and metadata; watch bucket size.
  The native S3 disk also keeps small pointer files on the database's data volume
  under `/var/lib/clickhouse/disks/backups_s3/`. A full backup adds pointers for
  its files, incrementals add pointers for changed data, and downloading a base
  on another copy adds its pointers there. Watch every copy's local disk, not
  only the S3 bucket: running out of disk space or file entries can stop database
  writes. Use `df -h /var/lib/clickhouse`, `df -i /var/lib/clickhouse`, and
  `du -sh /var/lib/clickhouse/disks/backups_s3` inside each ClickHouse container.
  For illustration, a workload with roughly 1,000 wide parts and 80–120 files per
  part can add around 100–150 thousand pointer files and 0.5 GB per full backup.
  An ext4 volume with 100 GiB and its usual fixed allocation of roughly 6.5 million
  file entries could exhaust them in about 6–9 weeks at that rate. These are
  workload estimates, not a prediction for every installation. For new volumes,
  prefer a StorageClass using XFS, which allocates file entries as needed; it
  still needs enough disk space. Do not convert an existing data volume as part
  of enabling backups.
  Do not use bucket rules that expire current files by age: those rules do not
  understand full/incremental dependencies. The optional S3 cleaner selects
  complete sets; the separate local cleaner can remove records while their
  S3 backups stay. An optional bucket rule can expire saved older S3 versions
  after a chosen recovery period. See
  [backup cleanup](backup-cleanup.md#native-files-and-saved-s3-versions).
- **Restore is not yet supported or documented.** A successful backup Job is not
  proof that a restore works. The scheduled configuration disables cluster-wide
  backup/restore. Embedded mode ignores `restore_schema_on_cluster`; a separate
  administrator configuration and a tested restore procedure are still needed.
- **No backup alerts.** Watch for failed `otel-backup` Jobs and for expected
  scheduled Jobs that never ran; a skipped run produces no failed Job. Cleanup
  preview problems do not fail a Job after a verified backup: watch for log
  lines starting `Backup cleanup preview stopped:`, `Backup cleanup stopped:`, or
  `Backup local cleanup stopped:` and for the local-files warning. This chart does not send alerts for those conditions.
- **Freshness checks are a point-in-time check.** They exclude replicas with
  missing or delayed data before backup submission; pod Ready alone is not used.
  They do not prove that a restore succeeds or make concurrent writes a global
  database snapshot. A completed catalog entry still needs a tested restore.

## Interrupted base downloads

The backup software writes `metadata.json` last when downloading a backup. An interrupted
download can leave a local entry described as `broken metadata.json not found`
or `parse metadata.json error: ...`. The scheduler can work around that entry as
described above, but it does not remove the files.

To remove a specific incomplete entry manually, first pause scheduled work and
verify that no backup, restore, or cleanup is running on any copy. Check that
the local entry has one of those two descriptions and that the same name has a
healthy completed remote entry (`directory, embedded` or `tar, embedded`) in the shared catalog.
On the affected copy, use the configured tool's `delete local <name>` for that
exact entry. If the tool refuses because another backup depends on it, stop and
inspect that dependency; do not force deletion. Do not use this procedure for a
healthy `embedded` entry or one without a healthy remote counterpart. Avoid
`clean/local_broken`, which acts on all broken local entries rather than only
the entry you checked. Verify the remote backup still exists before resuming.

## Updating the images

The backup image digest is pinned because the startup script and scheduler were
tested against that exact build. A registry mirror is allowed if it serves the
same digest. When changing the backup image:

1. Under `charts/ao-data-platform`, update `values.yaml` and the digest-to-version
   map in `templates/_backup.tpl`. Check the allowed versions for S3 and
   database-disk deletion, their error messages and the condition that disables
   metrics and profiling on the backup port without a password.
2. Match the S3 deletion versions in `files/clickhouse-backup/backup_retention.py`.
   The scheduled job must provide the expected version explicitly.
3. Update the image pulls in `.circleci/config.yml`, the mirror and version
   tests in `hack/tests`, and the README and backup guides. The runtime tests
   use the chart default unless `BACKUP_TEST_IMAGE` selects a verified image.
   Check that deletion uses batches and that recovery still works.

For a ClickHouse server upgrade, keep `charts/ao-data-platform/values.yaml`, the CI pull, the runtime
test's `CH_IMAGE` default, and the documented version together. Test the chosen
server and backup versions together, including a real full and incremental
backup; testing an older server does not validate the newly selected pair.
