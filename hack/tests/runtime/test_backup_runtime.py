"""Opt-in Docker checks using public stock images and generated test credentials.

RUN_BACKUP_RUNTIME=1 HELM=/path/to/helm python3 -m unittest discover \
    -s hack/tests/runtime -p 'test*runtime.py' -v
Requires PyYAML and the images below. Containers share isolated network namespaces;
no AWS or Kubernetes calls are made. Only containers created here are removed.
"""

import inspect
import json
import os
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import xml.etree.ElementTree as ET

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_backup_chart import CHART, one, pod, render, render_secret_template

CH_IMAGE = os.environ.get("CLICKHOUSE_TEST_IMAGE", "clickhouse/clickhouse-server:26.4.3")
PYTHON_IMAGE = os.environ.get("BACKUP_PYTHON_IMAGE", "python:3.12-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e")
S3_IMAGE = os.environ.get("BACKUP_S3_IMAGE", "chainguard/minio@sha256:0f95aa412a12351a95bb43c3b54b66440eb0aa022bb3f3458942678a489e915b")
WRAPPER = CHART / "files/clickhouse-backup/start-backup.sh"
BASE = """<clickhouse><logger><level>error</level><console>1</console></logger>
<max_thread_pool_size>256</max_thread_pool_size><background_schedule_pool_size>16</background_schedule_pool_size>
<background_buffer_flush_schedule_pool_size>4</background_buffer_flush_schedule_pool_size>
<background_message_broker_schedule_pool_size>4</background_message_broker_schedule_pool_size>
<background_distributed_schedule_pool_size>4</background_distributed_schedule_pool_size>
<listen_host>0.0.0.0</listen_host><http_port>8123</http_port>
</clickhouse>"""
KEEPER = """<clickhouse><keeper_server><tcp_port>9181</tcp_port><server_id>1</server_id>
<log_storage_path>/var/lib/clickhouse/keeper/log</log_storage_path>
<snapshot_storage_path>/var/lib/clickhouse/keeper/snapshots</snapshot_storage_path>
<coordination_settings><operation_timeout_ms>10000</operation_timeout_ms>
<session_timeout_ms>30000</session_timeout_ms></coordination_settings>
<raft_configuration><server><id>1</id><hostname>127.0.0.1</hostname><port>9234</port>
</server></raft_configuration></keeper_server>
<zookeeper><node><host>127.0.0.1</host><port>9181</port></node></zookeeper></clickhouse>"""


def docker(*args, check=True, timeout=45, input=None):
    result = subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, input=input)
    if check and result.returncode:
        raise AssertionError(f"Docker {args[0]} failed with exit code {result.returncode}")
    return result


def replace(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_suffix(".pending")
    staged.write_text(value)
    staged.replace(path)


def project(directory, files):
    """Use the same ..data/key links as a Kubernetes projected directory."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    generation = directory / ("..generation-" + uuid.uuid4().hex[:8])
    generation.mkdir(mode=0o755)
    for key, value in files.items():
        replace(generation / key, value)
    names = {Path(key).parts[0] for key in files}
    for child in directory.iterdir():
        if not child.name.startswith("..") and child.name not in names:
            child.unlink()
    pending = directory / "..pending"
    pending.symlink_to(generation.name, target_is_directory=True)
    pending.replace(directory / "..data")
    for name in names:
        link = directory / name
        if not link.is_symlink():
            link.symlink_to("..data/" + name, target_is_directory=(generation / name).is_dir())


def sync_projected_volumes(name, root, volumes):
    """Apply rotating file projections on Docker's Linux filesystem.

    macOS bind mounts can keep resolving the old ..data symlink generation.
    """
    payload = {}
    args = ["run", "--rm", "-i", "--name", name + "-projector", "--network", "none"]
    for kind, volume in volumes.items():
        args += ["--mount", f"type=volume,source={volume},target=/projection/{kind}"]
        generation = (root / kind / "..data").resolve()
        payload[kind] = {str(path.relative_to(generation)): path.read_text()
                         for path in generation.rglob("*") if path.is_file()}
    script = "import json, sys, uuid\nfrom pathlib import Path\n" + inspect.getsource(replace) + inspect.getsource(project)
    script += "\nfor kind, files in json.load(sys.stdin).items():\n    project(Path('/projection') / kind, files)\n"
    docker(*args, PYTHON_IMAGE, "python", "-c", script, input=json.dumps(payload))


def local_s3_request(method, path, access_key, secret_key):
    """Sign a request to the disposable MinIO server using only the stdlib."""
    from datetime import datetime, timezone
    import hashlib
    import hmac
    import urllib.request

    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    body_hash = hashlib.sha256(b"").hexdigest()
    headers = {"host": "127.0.0.1:9001", "x-amz-content-sha256": body_hash, "x-amz-date": now}
    signed_headers = ";".join(headers)
    canonical = "\n".join((method, path, "", "".join(key + ":" + value + "\n" for key, value in headers.items()),
                            signed_headers, body_hash))
    scope = now[:8] + "/us-east-1/s3/aws4_request"
    to_sign = "\n".join(("AWS4-HMAC-SHA256", now, scope, hashlib.sha256(canonical.encode()).hexdigest()))
    key = ("AWS4" + secret_key).encode()
    for part in (now[:8], "us-east-1", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = ("AWS4-HMAC-SHA256 Credential=" + access_key + "/" + scope
                                + ", SignedHeaders=" + signed_headers + ", Signature=" + signature)
    request = urllib.request.Request("http://127.0.0.1:9001" + path, method=method,
                                     data=b"" if method == "PUT" else None, headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.read()


class Database:
    def __init__(self, root, documents, passwords, *, missing=False, access_check=False, keeper=False,
                 network="none", s3_credentials=None):
        self.root, self.passwords = root, passwords
        self.name = "backup-runtime-db-" + uuid.uuid4().hex[:10]
        self.started = False
        self.network, self.s3_credentials = network, s3_credentials
        self.data_volume = self.name + "-data" if s3_credentials else None
        self.auth_volumes = {kind: self.name + "-" + kind for kind in ("user", "probe")}
        self.documents = documents
        root.mkdir(parents=True)
        configuration = one(documents, "ClickHouseInstallation")["spec"]["configuration"]
        files = configuration["files"]
        # Keep every rendered config file, including the real S3 disk. Filtering
        # only the auth-store file would hide database startup failures in S3.
        config = {name.removeprefix("config.d/"): value for name, value in files.items()
                  if name.startswith("config.d/")}
        self.rendered_config_keys = set(config)
        config["runtime.xml"] = BASE
        if keeper:
            config["keeper.xml"] = KEEPER
        auth = one(documents, "ConfigMap", "otel-backup-auth")["data"]
        config["backup-users.xml"] = auth["backup-users.xml"]
        if access_check:
            disk = ET.fromstring(config["backup.xml"])
            setting = disk.find("storage_configuration/disks/backups_s3/skip_access_check")
            if setting is None:
                raise AssertionError("Rendered backup disk lost skip_access_check")
            setting.text = "false"
            config["backup.xml"] = ET.tostring(disk, encoding="unicode")
        if s3_credentials:
            disk = ET.fromstring(config["backup.xml"])
            disk.find("storage_configuration/disks/backups_s3/endpoint").text = "http://127.0.0.1:9001/runtime-backups/test/native/"
            config["backup.xml"] = ET.tostring(disk, encoding="unicode")
        project(root / "config", config)
        users = {name.removeprefix("users.d/"): value for name, value in files.items()
                 if name.startswith("users.d/")}
        # The operator turns configuration.profiles into users.d XML in a real install.
        profiles = ET.Element("clickhouse")
        profile_root = ET.SubElement(profiles, "profiles")
        for path, value in configuration.get("profiles", {}).items():
            node = profile_root
            for part in path.split("/"):
                child = node.find(part)
                node = ET.SubElement(node, part) if child is None else child
            node.text = str(value)
        users["operator-profiles.xml"] = ET.tostring(profiles, encoding="unicode")
        project(root / "users", users)
        shared = one(documents, "ExternalSecret", "ao-clickhouse-auth-methods")["spec"]["target"]["template"]["data"]["auth.xml"]
        values = {name + "_password": password for name, password in passwords.items()}
        values.update({item["secretKey"]: "-" for item in one(documents, "ExternalSecret", "ao-clickhouse-auth-methods")["spec"]["data"]
                       if item["secretKey"].endswith("_previous")})
        project(root / "shared", {"auth.xml": render_secret_template(shared, values).replace("\\n", "\n")})
        include = ET.fromstring(files["users.d/auth-methods.xml"]).findtext("include_from")
        self.mounts = [(root / "config", "/etc/clickhouse-server/config.d"),
                       (root / "users", "/etc/clickhouse-server/users.d"),
                       (root / "shared", str(Path(include).parent))]
        for kind in ("user", "probe"):
            project(root / kind, {"users.xml": auth[kind + ".xml"]})
            self.mounts.append((root / kind, "/etc/clickhouse-backup-auth/" + kind))
        if not missing:
            self.credentials("valid")

    def credentials(self, phase):
        base = one(self.documents, "ConfigMap", "otel-backup-auth")["data"]
        for kind, username, secret in (("user", "backup", "ao-clickhouse-backup-credentials"),
                                       ("probe", "backup_probe", "ao-clickhouse-backup-probe-credentials")):
            files = {"users.xml": base[kind + ".xml"]}
            if phase != "missing":
                password = {"valid": self.passwords[username], "empty": "",
                            "special": 'dummy <xml> & "password"'}[phase]
                template = one(self.documents, "ExternalSecret", secret)["spec"]["target"]["template"]["data"]["auth.xml"]
                files["users.d/auth.xml"] = render_secret_template(template, {"password": password, "previous": "-"})
            project(self.root / kind, files)
        if self.started:
            self.sync_credentials()

    def sync_credentials(self):
        sync_projected_volumes(self.name, self.root, self.auth_volumes)

    def start(self, wait=True):
        self.sync_credentials()
        args = ["run", "-d", "--name", self.name, "--network", self.network,
                "--cpus", "2", "--memory", "2g", "--env", "CLICKHOUSE_SKIP_USER_SETUP=1",
                "--env", "AWS_EC2_METADATA_DISABLED=true",
                "--env", "AWS_ACCESS_KEY_ID=" + (self.s3_credentials or {}).get("access_key", "dummy"),
                "--env", "AWS_SECRET_ACCESS_KEY=" + (self.s3_credentials or {}).get("secret_key", "dummy"),
                "--tmpfs", "/var/log/clickhouse-server:rw,size=33554432"]
        if self.data_volume:
            args += ["--mount", f"type=volume,source={self.data_volume},target=/var/lib/clickhouse"]
        else:
            args += ["--tmpfs", "/var/lib/clickhouse:rw,size=536870912"]
        if self.network == "none":
            args += ["--hostname", "localhost"]
        for source, target in self.mounts:
            if source.name in self.auth_volumes:
                args += ["--mount", f"type=volume,source={self.auth_volumes[source.name]},target={target},readonly"]
            else:
                args += ["--mount", f"type=bind,source={source},target={target},readonly"]
        docker(*args, CH_IMAGE)
        self.started = True
        if wait:
            self.wait()

    def query(self, query="SELECT 1", user="admin", password=None):
        password = self.passwords[user] if password is None else password
        return docker("exec", self.name, "clickhouse-client", "--user", user,
                      "--password", password, "--query", query, check=False, timeout=8)

    def running(self):
        return docker("inspect", "--format", "{{.State.Running}}", self.name).stdout.strip() == "true"

    def wait(self):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if self.query().returncode == 0:
                return
            if not self.running():
                break
            time.sleep(0.5)
        raise AssertionError("ClickHouse did not start with the rendered configuration")

    def restart(self):
        docker("restart", "--time", "2", self.name)
        self.wait()

    def close(self):
        docker("rm", "-f", "-v", self.name, self.name + "-projector", check=False)
        for volume in self.auth_volumes.values():
            docker("volume", "rm", volume, check=False)
        if self.data_volume:
            docker("volume", "rm", self.data_volume, check=False)


def backup_documents(image=None):
    overrides = ["clickhouse.backup.sidecar.image=" + image] if image else []
    return render("tls.enabled=false", "clickhouse.admin.enabled=true",
                  "clickhouse.admin.externalSecret.secretStoreRef.name=ci-placeholder",
                  "clickhouse.admin.externalSecret.remoteRef.key=ci-admin",
                  "clickhouse.backup.cleanup.enabled=true", *overrides)


class BackupRuntimeHelpers:
    """Shared setup and containers, without inherited test methods."""

    @classmethod
    def setUpClass(cls):
        cls.documents = backup_documents(os.environ.get("BACKUP_TEST_IMAGE"))
        job = one(cls.documents, "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        cls.backup_image_version = next(item["value"] for item in job["containers"][0]["env"]
                                        if item["name"] == "BACKUP_CLEANUP_IMAGE_VERSION")
        cls.passwords = {name: "dummy-" + uuid.uuid4().hex for name in
                         ("admin", "otel", "schema_owner", "llm_worker", "monte_carlo", "backup", "backup_probe")}


    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="backup-runtime-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.sequence = 0
        self.wrapper_projections = {}


    def start_wrapper(self, database, root, *, revision="revision-1", projected_credentials=False):
        name = "backup-runtime-api-" + uuid.uuid4().hex[:10]
        config, api = root / "config", root / "api"
        config.mkdir(mode=0o755, exist_ok=True)
        api.mkdir(mode=0o755, exist_ok=True)
        project(root / "scripts", {"start-backup.sh": WRAPPER.read_text()})
        volumes = {kind: name + "-" + kind for kind in ("config", "api")} if projected_credentials else {}
        for volume in volumes.values():
            self.addCleanup(lambda volume=volume: docker("volume", "rm", volume, check=False))
        self.addCleanup(lambda: docker("rm", "-f", "-v", name, name + "-projector", check=False))
        if volumes:
            for kind in volumes:
                self.wrapper_projections[root / kind] = (name, root, volumes)
            sync_projected_volumes(name, root, volumes)
        args = ["run", "-d", "--name", name, "--network", "container:" + database.name,
               "--user", "101:101", "--read-only", "--tmpfs", "/tmp:rw,size=33554432,uid=101,gid=101",
               "--tmpfs", "/tmp/clickhouse-backup:rw,size=1048576,uid=101,gid=101",
               "--env", "BACKUP_PASSWORD_REVISION=" + revision,
               "--mount", f"type=bind,source={root / 'scripts'},target=/scripts,readonly",
               "--entrypoint", "/bin/sh"]
        spec = pod(one(self.documents, "ClickHouseInstallation"))
        sidecar = next(c for c in spec["containers"] if c["name"] == "clickhouse-backup")
        for item in sidecar["env"]:
            if item["name"] in ("API_ENABLE_METRICS", "API_ENABLE_PPROF"):
                args += ["--env", item["name"] + "=" + item["value"]]
        if database.s3_credentials:
            # Native S3 deletion follows the disk's environment-credential
            # setting, separately from the catalog credentials in config.yml.
            args += ["--env", "AWS_EC2_METADATA_DISABLED=true",
                     "--env", "AWS_ACCESS_KEY_ID=" + database.s3_credentials["access_key"],
                     "--env", "AWS_SECRET_ACCESS_KEY=" + database.s3_credentials["secret_key"]]
        for kind, directory, target in (("config", config, "/etc/clickhouse-backup"),
                                         ("api", api, "/etc/clickhouse-backup-api")):
            source = f"type=volume,source={volumes[kind]}" if volumes else f"type=bind,source={directory}"
            args += ["--mount", source + f",target={target},readonly"]
        if database.data_volume:
            args += ["--mount", f"type=volume,source={database.data_volume},target=/var/lib/clickhouse"]
        docker(*args, sidecar["image"], "/scripts/start-backup.sh")
        database.backup_container = name
        return name


    def config_source(self, password=None):
        template = one(self.documents, "ExternalSecret", "ao-clickhouse-backup-credentials")["spec"]["target"]["template"]["data"]["config.yml"]
        config = yaml.safe_load(render_secret_template(template, {"password": self.passwords["backup"]}))
        # Keep the rendered embedded-backup and stock timeout settings. All
        # operations here are local; no remote catalog is needed for API checks.
        config["general"]["remote_storage"] = "none"
        return {"config.yml": yaml.safe_dump(config), "password": self.passwords["backup"] if password is None else password}


    def assert_clean_logs(self, name):
        logs = docker("logs", name)
        for password in [*self.passwords.values(), "dummy-api-password", "rotated-api-password"]:
            self.assertNotIn(password, logs.stdout + logs.stderr)


    def runtime_python(self, namespace, script, **environment):
        name = "backup-runtime-client-" + uuid.uuid4().hex[:10]
        self.addCleanup(lambda: docker("rm", "-f", name, check=False))
        args = ["run", "--rm", "--name", name, "--network", "container:" + namespace,
                "--mount", f"type=bind,source={CHART / 'files/clickhouse-backup'},target=/test,readonly"]
        for key, value in environment.items():
            args += ["--env", key + "=" + value]
        result = docker(*args, PYTHON_IMAGE, "python", "-c", script, timeout=240, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout


    def start_s3(self):
        storage = "backup-runtime-s3-" + uuid.uuid4().hex[:10]
        credentials = {"access_key": "runtime-" + uuid.uuid4().hex, "secret_key": uuid.uuid4().hex}
        self.addCleanup(lambda: docker("rm", "-f", "-v", storage, check=False))
        # Every service shares this isolated network namespace. No test service
        # can reach AWS, and no ports are published on the developer's machine.
        docker("run", "-d", "--name", storage, "--network", "none", "--memory", "512m",
               "--tmpfs", "/data:rw,size=268435456,uid=65532,gid=65532",
               "--env", "MINIO_ROOT_USER=" + credentials["access_key"],
               "--env", "MINIO_ROOT_PASSWORD=" + credentials["secret_key"],
               "--env", "MINIO_PROMETHEUS_AUTH_TYPE=public",
               S3_IMAGE, "server", "/data", "--address", ":9001", "--console-address", ":9002")
        s3_environment = {"S3_ACCESS_KEY": credentials["access_key"], "S3_SECRET_KEY": credentials["secret_key"]}
        s3_script = "import json, os, time, urllib.request\n" + inspect.getsource(local_s3_request)
        self.runtime_python(storage, s3_script + """
deadline = time.monotonic() + 30
while True:
    try:
        with urllib.request.urlopen('http://127.0.0.1:9001/minio/health/ready', timeout=2) as response:
            assert response.status == 200
        break
    except OSError:
        if time.monotonic() >= deadline:
            raise
        time.sleep(0.2)
local_s3_request('PUT', '/runtime-backups', os.environ['S3_ACCESS_KEY'], os.environ['S3_SECRET_KEY'])
""", **s3_environment)
        return storage, credentials



@unittest.skipUnless(os.environ.get("RUN_BACKUP_RUNTIME") == "1", "opt-in local Docker test")
class BackupRuntimeTests(BackupRuntimeHelpers, unittest.TestCase):
    def db(self, *, documents=None, **options):
        self.sequence += 1
        database = Database(self.root / str(self.sequence), documents or self.documents, self.passwords, **options)
        self.addCleanup(database.close)
        database.start(wait=not options.get("access_check"))
        return database

    def ordinary_users_work(self, database):
        for user in ("otel", "schema_owner", "llm_worker", "monte_carlo"):
            self.assertEqual(database.query(user=user).returncode, 0, "Ordinary user login failed: " + user)
        result = database.query(
            "SELECT name, value FROM system.settings WHERE name IN "
            "('input_format_try_infer_dates', 'input_format_try_infer_datetimes') FORMAT JSONEachRow",
            user="otel",
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            {row["name"]: row["value"] for row in map(json.loads, result.stdout.splitlines())},
            {"input_format_try_infer_dates": "0", "input_format_try_infer_datetimes": "0"},
        )
        self.assertTrue(database.running())

    def test_missing_optional_credentials_preserve_ordinary_users_on_start_and_restart(self):
        database = self.db(missing=True)
        for _ in range(2):
            self.ordinary_users_work(database)
            for user in ("backup", "backup_probe"):
                self.assertNotEqual(database.query(user=user, password="").returncode, 0)
            database.restart()

    def test_optional_credentials_arrive_change_and_disappear_without_passwordless_users(self):
        database = self.db(missing=True)
        for phase in ("valid", "empty", "special", "missing"):
            with self.subTest(phase=phase):
                database.credentials(phase)
                self.assertEqual(database.query("SYSTEM RELOAD CONFIG").returncode, 0)
                for restart in (False, True):
                    if restart:
                        database.restart()
                    self.ordinary_users_work(database)
                    for user in ("backup", "backup_probe"):
                        self.assertNotEqual(database.query(user=user, password="").returncode, 0)
                        self.assertNotEqual(database.query(user=user, password="-").returncode, 0)
                        if phase in ("valid", "special"):
                            password = self.passwords[user] if phase == "valid" else 'dummy <xml> & "password"'
                            self.assertEqual(database.query(user=user, password=password).returncode, 0)
                        else:
                            count = database.query("SELECT count() FROM system.users WHERE name='" + user + "'")
                            self.assertEqual(count.stdout.strip(), "0")

    def test_unreachable_s3_does_not_block_startup_but_negative_control_fails(self):
        database = self.db()
        self.assertIn("backup.xml", database.rendered_config_keys)
        expected = {Path(name).name for name in one(self.documents, "ClickHouseInstallation")["spec"]["configuration"]["files"]
                    if name.startswith("config.d/")}
        self.assertEqual(database.rendered_config_keys, expected)
        self.ordinary_users_work(database)
        database.restart()
        failing = self.db(access_check=True)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and failing.running():
            time.sleep(0.5)
        self.assertFalse(failing.running(), "Without skip_access_check the unreachable disk must fail startup")
        logs = docker("logs", failing.name)
        self.assertIn("backups_s3", logs.stdout + logs.stderr)

    def probe_result(self, database, replicas=2):
        script = """import json, os, sys
sys.path.insert(0, '/test')
import run_backup as backup
api = backup.API('http://127.0.0.1:8123', 'backup_probe', os.environ['PROBE_PASSWORD'], backup_api=False)
rows = api.request('GET', '/', {'query': backup.REPLICA_QUERY})
try:
    fresh = backup.replica_is_fresh(api, replica_count=int(sys.argv[1]))
    print(json.dumps({'fresh': fresh, 'rows': rows}))
except backup.ReplicaError:
    print(json.dumps({'metadata_error': True, 'rows': rows}))
"""
        result = docker("run", "--rm", "--network", "container:" + database.name,
                        "--env", "PROBE_PASSWORD=" + self.passwords["backup_probe"],
                        "--mount", f"type=bind,source={CHART / 'files/clickhouse-backup'},target=/test,readonly",
                        PYTHON_IMAGE, "python", "-c", script, str(replicas))
        return json.loads(result.stdout)

    def test_real_http_probe_query_with_rendered_grants_and_replicated_table(self):
        database = self.db(keeper=True)
        self.assertEqual(database.query("CREATE DATABASE otel_traces").returncode, 0)
        self.assertEqual(database.query("CREATE TABLE otel_traces.plain (id UInt64) ENGINE=MergeTree ORDER BY id").returncode, 0)
        self.assertEqual(self.probe_result(database, replicas=1), {"fresh": True, "rows": []})
        self.assertEqual(self.probe_result(database), {"metadata_error": True, "rows": []})
        self.assertEqual(database.query("CREATE TABLE otel_traces.replicated (id UInt64) ENGINE=ReplicatedMergeTree('/test/replicated', 'one') ORDER BY id").returncode, 0)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            result = self.probe_result(database)
            if result.get("fresh"):
                break
            time.sleep(0.5)
        self.assertTrue(result.get("fresh"), "The real HTTP freshness query must accept the caught-up table")
        self.assertEqual([row["table"] for row in result["rows"]], ["replicated"])
        for row in result["rows"]:
            for field in ("is_readonly", "is_session_expired", "absolute_delay"):
                self.assertIs(type(row[field]), int)
        self.assertNotEqual(database.query("SELECT * FROM otel_traces.plain", user="backup_probe").returncode, 0)

    def update_projection(self, directory, files):
        project(directory, files)
        if directory in self.wrapper_projections:
            sync_projected_volumes(*self.wrapper_projections[directory])
        # The next poll must explain this update, not an earlier missing key.
        return datetime.now(timezone.utc).isoformat()

    def assert_waiting(self, name, reason, *, since=None):
        since = since or docker("inspect", "--format", "{{.State.StartedAt}}", name).stdout.strip()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            logs = docker("logs", "--since", since, name)
            if "Waiting for backup credentials: " + reason + "." in logs.stdout + logs.stderr:
                break
            time.sleep(0.2)
        else:
            self.fail("The startup wrapper never reported the current waiting reason: " + reason)
        # Observe at least two complete 2-second polls after the wrapper starts.
        deadline = time.monotonic() + 4.2
        while time.monotonic() < deadline:
            self.assertEqual(docker("inspect", "--format", "{{.State.Running}}", name).stdout.strip(), "true")
            command = docker("exec", name, "cat", "/proc/1/cmdline").stdout
            self.assertIn("start-backup.sh", command, "The child started before required credentials existed")
            time.sleep(0.3)
        self.assert_clean_logs(name)

    def request_status(self, database, path="/backup/status", password="dummy-api-password"):
        script = """import base64, sys, urllib.request, urllib.error
request = urllib.request.Request('http://127.0.0.1:7171' + sys.argv[1])
if sys.argv[2]:
    request.add_header('Authorization', 'Basic ' + base64.b64encode(('backup:' + sys.argv[2]).encode()).decode())
try:
    print(urllib.request.urlopen(request, timeout=2).status)
except urllib.error.HTTPError as error:
    print(error.code)
"""
        result = docker("run", "--rm", "--network", "container:" + database.name,
                        PYTHON_IMAGE, "python", "-c", script, path, password, check=False, timeout=10)
        return int(result.stdout.strip()) if result.returncode == 0 else None

    def assert_started(self, name, database):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.request_status(database) == 200:
                self.assert_clean_logs(name)
                self.assertEqual(self.request_status(database, password=""), 401)
                return
            time.sleep(0.5)
        self.fail("The stock authenticated backup API did not start")

    def test_stock_wrapper_waits_for_database_configuration_and_password(self):
        database = self.db()
        project(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1"})
        name = self.start_wrapper(database, self.root, projected_credentials=True)
        self.assert_waiting(name, "database configuration is missing")
        source = self.config_source()
        # The rendered source may omit/empty its YAML password: the separate
        # nonempty file supplies CLICKHOUSE_PASSWORD to the stock process.
        config = yaml.safe_load(source["config.yml"])
        config["clickhouse"]["password"] = ""
        source["config.yml"] = yaml.safe_dump(config)
        since = self.update_projection(self.root / "config", {"config.yml": source["config.yml"]})
        self.assert_waiting(name, "database password is missing", since=since)
        since = self.update_projection(self.root / "config", self.config_source(password=""))
        self.assert_waiting(name, "database password is empty", since=since)
        invalid = dict(source, **{"config.yml": "clickhouse: [" + self.passwords["backup"]})
        since = self.update_projection(self.root / "config", invalid)
        self.assert_waiting(name, "database configuration is not valid", since=since)
        # Positive case: an empty YAML password is valid when the separate
        # password file is present and nonempty.
        self.assertEqual(yaml.safe_load(source["config.yml"])["clickhouse"]["password"], "")
        self.assertTrue(source["password"])
        self.update_projection(self.root / "config", source)
        self.assert_started(name, database)
        for path in ("/metrics", "/debug/pprof/"):
            self.assertIn(self.request_status(database, path, password=""), (401, 404))
        health_status = 401 if self.backup_image_version in ("2.8.1", "2.8.2") else 200
        self.assertEqual(self.request_status(database, "/health", password=""), health_status)

    def test_stock_wrapper_waits_for_empty_or_mismatched_api_credentials(self):
        database = self.db()
        project(self.root / "config", self.config_source())
        name = self.start_wrapper(database, self.root, projected_credentials=True)
        self.assert_waiting(name, "API revision is missing or does not match")
        since = self.update_projection(self.root / "api", {"password": "", "revision": "revision-1"})
        self.assert_waiting(name, "API password is empty", since=since)
        since = self.update_projection(self.root / "api", {"password": "dummy-api-password", "revision": "old-revision"})
        self.assert_waiting(name, "API revision is missing or does not match", since=since)
        since = self.update_projection(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1\n"})
        self.assert_waiting(name, "API revision is missing or does not match", since=since)
        self.update_projection(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1"})
        self.assert_started(name, database)

    def test_stock_wrapper_requires_an_expected_revision(self):
        database = self.db()
        project(self.root / "config", self.config_source())
        project(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1"})
        name = self.start_wrapper(database, self.root, revision="")
        self.assert_waiting(name, "expected API revision is missing")

    def test_stock_api_keeps_startup_credentials_and_configuration_until_restart(self):
        database = self.db()
        source = self.config_source()
        project(self.root / "config", source)
        project(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1"})
        name = self.start_wrapper(database, self.root)
        self.assert_started(name, database)
        snapshot = docker("exec", name, "cat", "/tmp/clickhouse-backup/config.yml").stdout
        self.assertEqual(yaml.safe_load(snapshot), yaml.safe_load(source["config.yml"]))
        changed = yaml.safe_load(source["config.yml"])
        changed["clickhouse"].update(host="127.0.0.2", password="rotated-database-password")
        project(self.root / "config", {"config.yml": yaml.safe_dump(changed), "password": "rotated-database-password"})
        project(self.root / "api", {"password": "rotated-api-password", "revision": "revision-2"})
        self.assertEqual(docker("exec", name, "cat", "/tmp/clickhouse-backup/config.yml").stdout, snapshot)
        self.assertEqual(self.request_status(database), 200)
        self.assertEqual(self.request_status(database, path="/backup/tables"), 200)
        for path in ("/etc/clickhouse-backup/password", "/etc/clickhouse-backup-api/password"):
            self.assertNotEqual(docker("exec", name, "sh", "-c", 'echo forbidden >> "$1"', "_", path, check=False).returncode, 0)
        self.assert_clean_logs(name)

    def test_sql_cannot_borrow_server_s3_credentials_but_backup_disk_can(self):
        storage, credentials = self.start_s3()
        database = self.db(network="container:" + storage, s3_credentials=credentials)
        endpoint = "http://127.0.0.1:9001/runtime-backups/test/queries/"
        explicit_keys = "'" + credentials["access_key"] + "', '" + credentials["secret_key"] + "', "

        def s3(path, keys=""):
            return "s3('" + endpoint + path + "', " + keys + "'CSV', 'id UInt64')"

        def prepare_database(instance):
            for query in ("CREATE DATABASE otel_traces",
                          "CREATE TABLE otel_traces.runtime_sample (id UInt64) ENGINE=MergeTree ORDER BY id",
                          "INSERT INTO otel_traces.runtime_sample VALUES (1)",
                          "CREATE TABLE otel_traces.runtime_s3 (id UInt64) ENGINE=S3('"
                          + endpoint + "read.csv', 'CSV')"):
                result = instance.query(query)
                self.assertEqual(result.returncode, 0, result.stderr)

        def keyless_queries(prefix):
            return (
                ("table-function-read", "SELECT id FROM " + s3("read.csv"), "7"),
                ("table-function-write", "INSERT INTO FUNCTION " + s3(prefix + "-write.csv") + " SELECT 8", ""),
                ("s3-engine-read", "SELECT id FROM otel_traces.runtime_s3", "7"),
                ("backup-to-s3", "BACKUP TABLE otel_traces.runtime_sample TO S3('"
                 + endpoint + prefix + "-backup')", "BACKUP_CREATED"),
            )

        # The default ingestion user has broad SQL grants. Prove that neither
        # missing SQL permissions nor an unreachable object store explains a
        # failed keyless request: explicit, disposable keys work for this user.
        query = "INSERT INTO FUNCTION " + s3("read.csv", explicit_keys) + " SELECT 7"
        result = database.query(query, user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = database.query("SELECT id FROM " + s3("read.csv", explicit_keys), user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "7")
        prepare_database(database)
        result = database.query(
            "CREATE TABLE otel_traces.runtime_s3_explicit (id UInt64) ENGINE=S3('"
            + endpoint + "read.csv', " + explicit_keys + "'CSV')", user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = database.query("SELECT id FROM otel_traces.runtime_s3_explicit", user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "7")
        result = database.query(
            "BACKUP TABLE otel_traces.runtime_sample TO S3('" + endpoint + "explicit-backup', '"
            + credentials["access_key"] + "', '" + credentials["secret_key"] + "')", user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("BACKUP_CREATED", result.stdout)

        for operation, query, _ in keyless_queries("blocked"):
            with self.subTest(operation=operation, guarded=True):
                result = database.query(query, user="otel")
                self.assertNotEqual(result.returncode, 0, "SQL borrowed the server's S3 credentials")
                self.assertIn("(S3_ERROR)", result.stderr)
                if operation == "backup-to-s3":
                    self.assertIn("Access Denied", result.stderr)
                else:
                    self.assertIn("HTTP response code: 403", result.stderr)

        result = database.query(
            "BACKUP TABLE otel_traces.runtime_sample TO Disk('backups_s3', 'credentials-check')", user="backup")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("BACKUP_CREATED", result.stdout)

        # Remove only the global guard and repeat against the same private
        # store. All four keyless operations must then succeed, reproducing the
        # original exposure while leaving the backup disk setting unchanged.
        database.close()
        documents = deepcopy(self.documents)
        files = one(documents, "ClickHouseInstallation")["spec"]["configuration"]["files"]
        config = ET.fromstring(files["config.d/backup.xml"])
        global_s3 = config.find("s3")
        self.assertIsNotNone(global_s3)
        credential_setting = global_s3.find("use_environment_credentials")
        self.assertIsNotNone(credential_setting)
        global_s3.remove(credential_setting)
        files["config.d/backup.xml"] = ET.tostring(config, encoding="unicode")
        unguarded = self.db(documents=documents, network="container:" + storage, s3_credentials=credentials)
        prepare_database(unguarded)
        for operation, query, expected in keyless_queries("control"):
            with self.subTest(operation=operation, guarded=False):
                result = unguarded.query(query, user="otel")
                self.assertEqual(result.returncode, 0, result.stderr)
                if operation == "backup-to-s3":
                    self.assertIn(expected, result.stdout)
                else:
                    self.assertEqual(result.stdout.strip(), expected)
        result = unguarded.query("SELECT id FROM " + s3("control-write.csv"), user="otel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "8")

    def test_real_scheduler_creates_full_then_incremental_with_stock_api_and_s3(self):
        storage, credentials = self.start_s3()
        s3_environment = {"S3_ACCESS_KEY": credentials["access_key"], "S3_SECRET_KEY": credentials["secret_key"]}
        s3_script = "import json, os, time, urllib.request\n" + inspect.getsource(local_s3_request)
        database = self.db(network="container:" + storage, s3_credentials=credentials)
        for query in ("CREATE DATABASE otel_traces",
                      "CREATE TABLE otel_traces.runtime_sample (id UInt64, message String) ENGINE=MergeTree ORDER BY id",
                      "INSERT INTO otel_traces.runtime_sample VALUES (1, 'first batch')"):
            self.assertEqual(database.query(query).returncode, 0)
        source = self.config_source()
        config = yaml.safe_load(source["config.yml"])
        config["general"]["remote_storage"] = "s3"
        config["s3"].update(endpoint="http://127.0.0.1:9001", bucket="runtime-backups", region="us-east-1",
                            path="test/catalog", force_path_style=True, disable_ssl=True, **credentials)
        source["config.yml"] = yaml.safe_dump(config)
        project(self.root / "config", source)
        project(self.root / "api", {"password": "dummy-api-password", "revision": "revision-1"})
        name = self.start_wrapper(database, self.root)
        self.assert_started(name, database)
        scheduler_script = """import json, os, sys
from datetime import datetime, timedelta, timezone
sys.path.insert(0, '/test')
import run_backup as backup
api = backup.API('http://127.0.0.1:7171', 'backup', 'dummy-api-password')
probe = backup.API('http://127.0.0.1:8123', 'backup_probe', os.environ['PROBE_PASSWORD'], backup_api=False)
now = datetime.fromisoformat(os.environ['TEST_DAY']) + timedelta(hours=int(os.environ['TEST_HOUR']))
name = backup.Scheduler([api], [probe], timeout=180, poll_seconds=0.2).run(now)
print(json.dumps({'name': name, 'remote': api.request('GET', '/backup/list/remote')}))
"""
        environment = {"PROBE_PASSWORD": self.passwords["backup_probe"],
                       "TEST_DAY": datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()}
        full = json.loads(self.runtime_python(database.name, scheduler_script, TEST_HOUR="0", **environment).splitlines()[-1])
        self.assertEqual(database.query("INSERT INTO otel_traces.runtime_sample VALUES (2, 'second batch')").returncode, 0)
        incremental = json.loads(self.runtime_python(database.name, scheduler_script, TEST_HOUR="4", **environment).splitlines()[-1])
        self.assertTrue(full["name"].startswith("ao-otel-full-"))
        self.assertTrue(incremental["name"].startswith("ao-otel-incremental-"))
        catalog = {row["name"]: row for row in incremental["remote"]}
        self.assertEqual(set(catalog), {full["name"], incremental["name"]})
        for backup_name, required in ((full["name"], ""), (incremental["name"], full["name"])):
            with self.subTest(backup=backup_name):
                self.assertEqual(catalog[backup_name]["desc"], "tar, embedded")
                self.assertEqual(catalog[backup_name]["location"], "remote")
                self.assertEqual(catalog[backup_name]["required"], required)
                metadata = json.loads(self.runtime_python(storage, s3_script + """
print(local_s3_request('GET', '/runtime-backups/test/catalog/' + os.environ['BACKUP_NAME'] + '/metadata.json',
                      os.environ['S3_ACCESS_KEY'], os.environ['S3_SECRET_KEY']).decode())
""", BACKUP_NAME=backup_name, **s3_environment))
                self.assertEqual(metadata["backup_name"], backup_name)
                self.assertEqual(metadata.get("required_backup", ""), required)
                self.assertIn("embedded", metadata["tags"])
                self.assertEqual(metadata["tables"], [{"database": "otel_traces", "table": "runtime_sample"}])
        self.assert_clean_logs(name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
