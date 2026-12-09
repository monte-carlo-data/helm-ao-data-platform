"""Run the rendered schema Job against two disposable ClickHouse replicas.

RUN_BACKUP_RUNTIME=1 python3 -m unittest discover -s hack/tests/runtime -p test_schema_job_runtime.py -v
"""

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from xml.etree import ElementTree as ET

if __package__:
    from .test_backup_runtime import CH_IMAGE, docker, one, render
    from .test_code_agent_feedback_runtime import RUNTIME_CONFIG, wait_for_clickhouse
else:
    from test_backup_runtime import CH_IMAGE, docker, one, render
    from test_code_agent_feedback_runtime import RUNTIME_CONFIG, wait_for_clickhouse


@unittest.skipUnless(os.getenv("RUN_BACKUP_RUNTIME") == "1", "opt-in ClickHouse test")
class SchemaJobTests(unittest.TestCase):
    def test_checks_every_replica_before_running_schema(self):
        documents = render(
            "clickhouse.replicasCount=2",
            "gateway.enabled=false",
            "tls.enabled=false",
            backup=False,
        )
        job = one(documents, "Job", "clickhouse-schema-1")["spec"]["template"]["spec"][
            "containers"
        ][0]
        config = one(documents, "ClickHouseInstallation")["spec"]["configuration"]
        users = ET.fromstring(config["files"]["users.d/auth-methods.xml"])
        grants = [q.text for q in users.findall("users/schema_owner/grants/query")]

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sql = root / "sql"
            sql.mkdir()
            for filename, content in one(documents, "ConfigMap", "clickhouse-schema")[
                "data"
            ].items():
                (sql / filename).write_text(content)

            # Each host has its own database files. They share the first host's Keeper.
            network = "schema-job-" + uuid.uuid4().hex[:10]
            docker("network", "create", "--internal", network)
            self.addCleanup(docker, "network", "rm", network, check=False)
            hosts = [network + "-a", network + "-b"]
            for index, host in enumerate(hosts):
                cluster = ET.fromstring(RUNTIME_CONFIG)
                cluster.find("zookeeper/node/host").text = hosts[0]
                if index:
                    cluster.remove(cluster.find("keeper_server"))
                shard = cluster.find("remote_servers/feedback_test/shard")
                shard.clear()
                for peer in hosts:
                    replica = ET.SubElement(shard, "replica")
                    ET.SubElement(replica, "host").text = peer
                    ET.SubElement(replica, "port").text = "9000"
                ET.SubElement(cluster.find("macros"), "cluster").text = "feedback_test"
                cluster.find("macros/replica").text = host
                ET.SubElement(cluster, "listen_host").text = "0.0.0.0"
                path = root / (host + ".xml")
                ET.ElementTree(cluster).write(path)
                alias = ["--network-alias", "clickhouse-otel"] if index == 0 else []
                docker(
                    "run",
                    "-d",
                    "--rm",
                    "--network",
                    network,
                    *alias,
                    "--name",
                    host,
                    "--hostname",
                    host,
                    "--memory",
                    "1500m",
                    "--cpus",
                    "2",
                    "-e",
                    "CLICKHOUSE_SKIP_USER_SETUP=1",
                    "-v",
                    f"{sql}:/sql:ro",
                    "-v",
                    f"{path}:/etc/clickhouse-server/config.d/test.xml:ro",
                    CH_IMAGE,
                )
                self.addCleanup(docker, "rm", "-f", host, check=False)

            def query(host, statement):
                return docker(
                    "exec",
                    host,
                    "clickhouse-client",
                    "--multiquery",
                    "--query",
                    statement,
                ).stdout.strip()

            def run_job():
                return docker(
                    "exec",
                    "-e",
                    "CLICKHOUSE_PASSWORD=test",
                    hosts[0],
                    *job["command"],
                    check=False,
                    timeout=120,
                )

            for host in hosts:
                wait_for_clickhouse(host)
                query(
                    host,
                    "CREATE USER schema_owner IDENTIFIED WITH sha256_password BY 'test';"
                    + ";".join(g + " TO schema_owner" for g in grants),
                )

            # Cover a fresh install and a repeat after the chart has created the view.
            for _ in range(2):
                result = run_job()
                self.assertEqual(result.returncode, 0, result.stderr)

            query(
                hosts[1],
                "DROP VIEW otel_traces.spans SYNC; "
                "CREATE TABLE otel_traces.spans(marker UInt64) ENGINE=MergeTree ORDER BY marker; "
                "INSERT INTO otel_traces.spans VALUES (42)",
            )
            result = run_job()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(
                f"otel_traces.spans on {hosts[1]} uses MergeTree", result.stderr
            )
            self.assertNotIn("Running schema migrations", result.stdout)
            self.assertEqual(
                query(hosts[1], "SELECT marker FROM otel_traces.spans"), "42"
            )

            docker("stop", "-t", "1", hosts[1])
            result = run_job()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(hosts[1], result.stderr)
            self.assertNotIn("Running schema migrations", result.stdout)
