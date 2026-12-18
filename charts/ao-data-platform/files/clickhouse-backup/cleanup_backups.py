#!/usr/bin/env python3
"""Preview legacy retention or select complete daily/weekly backup sets.

Call inside the same non-overlapping CronJob. Every copy and every dependency
must be readable. Only this scheduler's names are eligible; unrelated backups
and required bases are preserved.

The original count-and-age policy remains preview-only. The daily-weekly
policy delegates to backup_retention, which checks every copy's version
before each deletion.
"""

from datetime import datetime, timedelta, timezone
import time

from backup_common import (BackupError, DELETION_UNAVAILABLE, NAME_PREFIX, REMOTE_EMBEDDED_DESCRIPTIONS,
                           REQUEST_TIMEOUT_SECONDS, SCHEDULED_NAME, broken_local_entry)


READ_PATHS = frozenset(("/backup/actions", "/backup/list/remote", "/backup/list/local"))


def scheduled_time(name, now):
    match = SCHEDULED_NAME.fullmatch(name)
    if not match:
        if name.startswith(NAME_PREFIX):
            raise BackupError("Cleanup stopped: a scheduled backup name is malformed.")
        return None
    try:
        created = datetime.strptime(match[2], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise BackupError("Cleanup stopped: a backup timestamp is invalid.") from None
    if created > now:
        raise BackupError("Cleanup stopped: a backup timestamp is in the future.")
    return created


def catalog(rows, location, remote=None):
    """Map names to required bases; broken local entries map to None.

    Errors stay generic so description/parser text never reaches logs.
    """
    result = {}
    for row in rows:
        name, required = row.get("name"), row.get("required")
        description = row.get("desc")
        healthy = (description in REMOTE_EMBEDDED_DESCRIPTIONS if location == "remote"
                   else description == "embedded")
        broken = broken_local_entry(row)
        if (not isinstance(name, str) or not name or name in result
                or not isinstance(required, str) or row.get("location") != location
                or (not healthy
                    and not (location == "local" and broken and remote is not None
                             and (name in remote or SCHEDULED_NAME.fullmatch(name))))):
            raise BackupError("Cleanup stopped: backup metadata is broken, duplicated, or unsupported.")
        # None preserves the incomplete local entry in comparisons without
        # trusting its missing dependency. The healthy remote catalog remains
        # the only source for retention decisions. Never log parser messages.
        result[name] = None if broken else required
    return result


def plan(remote, now, keep_last=2, keep_days=0, latest_backup=None):
    """Keep newest individual backups, the age window, and all required bases.

    Local deletion also calls this function to validate the remote catalog.
    Keep the name, timestamp and complete dependency checks independent of the
    remote retention selection: local deletion safety depends on them.
    """
    if (type(keep_last) is not int or keep_last < 1
            or type(keep_days) is not int or keep_days < 0):
        raise BackupError("Cleanup needs a positive keep_last and nonnegative keep_days.")
    if now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise BackupError("Cleanup needs the current time in UTC.")
    dates = {name: scheduled_time(name, now) for name in remote}
    owned = {name for name, created in dates.items() if created is not None}
    for name, required in remote.items():
        if required and required not in remote:
            raise BackupError("Cleanup stopped: a backup's required base is missing.")
        if name in owned:
            is_full = SCHEDULED_NAME.fullmatch(name)[1] == "full"
            if is_full == bool(required):
                raise BackupError("Cleanup stopped: a scheduled backup has an invalid dependency.")
            if required and (required not in owned or dates[required] > dates[name]):
                raise BackupError("Cleanup stopped: a scheduled backup has an unexpected base.")

    # Validate every chain, including unrelated backups that may use our bases.
    ancestors = {}
    for name in remote:
        chain, required = set(), name
        while required:
            if required in chain:
                raise BackupError("Cleanup stopped: backup dependencies contain a cycle.")
            chain.add(required)
            required = remote[required]
        ancestors[name] = chain

    newest = sorted(owned, key=lambda name: (dates[name], name), reverse=True)
    if latest_backup is not None and latest_backup not in owned:
        raise BackupError("Cleanup stopped: the newly verified backup is missing.")
    kept = set(newest[:keep_last]) | (set(remote) - owned)
    if latest_backup:
        kept.add(latest_backup)
    if keep_days:
        cutoff = now - timedelta(days=keep_days)
        kept.update(name for name in owned if dates[name] >= cutoff)
    kept = set().union(*(ancestors[name] for name in kept)) if kept else set()

    # List a dependent before its base, even when timestamps are equal.
    remaining, ordered = owned - kept, []
    while remaining:
        bases = {remote[name] for name in remaining}
        ready = sorted(remaining - bases, key=lambda name: (dates[name], name), reverse=True)
        if not ready:
            raise BackupError("Cleanup stopped: deletion order could not be established.")
        ordered.extend(ready)
        remaining.difference_update(ready)
    return {"keep_last": keep_last, "keep_days": keep_days,
            "kept": sorted(owned & kept), "delete": ordered}


def local_record_warnings(remote, local):
    """Describe incomplete and unmatched records without trusting their contents."""
    return {"broken_local": [
        {"copy": index, "name": name}
        for index, entries in enumerate(local)
        for name, required in sorted(entries.items()) if required is None], "local_only": [
        {"copy": index, "name": name}
        for index, entries in enumerate(local)
        for name in sorted(entries) if name not in remote]}


class Cleaner:
    def __init__(self, apis, keep_last=2, keep_days=0, timeout=1800, clock=time.monotonic,
                 retention_policy="count-and-age", daily_days=7, history_days=30, delete_timeout=300):
        if not apis or timeout <= 0:
            raise BackupError("Cleanup requires at least one ClickHouse copy and a positive timeout.")
        endpoints = [api.endpoint for api in apis if getattr(api, "endpoint", None)]
        if len({id(api) for api in apis}) != len(apis) or len(set(endpoints)) != len(endpoints):
            raise BackupError("Cleanup requires different ClickHouse copy endpoints.")
        self.apis = tuple(apis)
        self.keep_last = keep_last
        self.keep_days = keep_days
        if retention_policy not in ("count-and-age", "daily-weekly"):
            raise BackupError("Cleanup retention policy must be count-and-age or daily-weekly.")
        self.retention_policy = retention_policy
        self.daily_days, self.history_days, self.timeout = daily_days, history_days, timeout
        self.delete_timeout = delete_timeout
        self.clock = clock
        self.deadline = clock() + timeout

    def request(self, index, method, path):
        if method != "GET" or path not in READ_PATHS:
            raise BackupError(DELETION_UNAVAILABLE)
        # Leave room for the same request timeout used by the backup API.
        if self.clock() + REQUEST_TIMEOUT_SECONDS > self.deadline:
            raise BackupError("Cleanup preview time limit reached; no files were changed.")
        return self.apis[index].request(method, path)

    def idle(self):
        for index in range(len(self.apis)):
            for row in self.request(index, "GET", "/backup/actions"):
                state, command = row.get("status"), row.get("command")
                if state not in ("success", "error", "cancel") or not isinstance(command, str) or not command:
                    raise BackupError("Cleanup stopped: a copy is busy or its action history is unreadable.")
                if command.startswith("delete ") and state != "success":
                    raise BackupError("Cleanup stopped: a previous deletion failed or was cancelled; "
                                      "it blocks previews until it leaves the action history "
                                      "(see docs/backup-cleanup.md).")

    def snapshot(self):
        self.idle()
        remote = [catalog(self.request(i, "GET", "/backup/list/remote"), "remote") for i in range(len(self.apis))]
        if any(entries != remote[0] for entries in remote[1:]):
            raise BackupError("Cleanup stopped: the copies disagree about remote backups.")
        local = [catalog(self.request(i, "GET", "/backup/list/local"), "local", remote[0]) for i in range(len(self.apis))]
        for entries in local:
            for name, required in entries.items():
                if name not in remote[0]:
                    if not SCHEDULED_NAME.fullmatch(name):
                        raise BackupError("Cleanup stopped: unrelated local metadata has no matching remote backup.")
                    # Interrupted uploads and manual remote removal can leave
                    # owned local files. Report them without trusting a base.
                    continue
                if required is not None and required != remote[0][name]:
                    raise BackupError("Cleanup stopped: local and remote backup dependencies disagree.")
        self.idle()
        return remote[0], local

    def unchanged(self, remote, local):
        # Do not report a retention decision from a catalog that changed while read.
        for index in range(len(self.apis)):
            if (catalog(self.request(index, "GET", "/backup/list/remote"), "remote") != remote
                    or catalog(self.request(index, "GET", "/backup/list/local"), "local", remote) != local[index]):
                raise BackupError("Cleanup stopped: backup metadata changed during cleanup.")
        self.idle()

    def run(self, now=None, latest_backup=None, execute=False):
        if type(execute) is not bool:
            raise BackupError("Cleanup execute must be an explicit boolean.")
        if self.retention_policy == "daily-weekly":
            from backup_retention import RemoteCleaner
            return RemoteCleaner(self.apis, self.daily_days, self.history_days, self.timeout, self.clock,
                                 delete_timeout=self.delete_timeout).run(
                now, latest_backup, execute)
        if execute:
            raise BackupError(DELETION_UNAVAILABLE)
        now = now or datetime.now(timezone.utc)
        remote, local = self.snapshot()
        result = plan(remote, now, self.keep_last, self.keep_days, latest_backup)
        result.update(mode="dry-run", deleted=[], **local_record_warnings(remote, local))
        self.unchanged(remote, local)
        return result
