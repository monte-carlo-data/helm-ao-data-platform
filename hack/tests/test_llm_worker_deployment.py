"""Checks for the rendered llm-worker Deployment.

Run after `helm dependency build charts/ao-data-platform` with PyYAML installed.
Set HELM to use a Helm binary outside PATH.
"""

import unittest

import yaml

from test_backup_chart import CHART, one
from test_table_grants import helm_template


class LlmWorkerDeploymentTests(unittest.TestCase):
    def test_keeps_setting_ch_database_for_older_workers(self):
        # A worker that serves every database its user can see ignores CH_DATABASE,
        # but older workers need it, and the chart doesn't pin the worker image.
        # The llm_worker user's grants cover only otel_traces (see
        # test_table_grants), so newer workers serve otel_traces too.
        result = helm_template(CHART)
        self.assertEqual(result.returncode, 0, result.stderr)
        documents = [doc for doc in yaml.safe_load_all(result.stdout) if doc]
        deployment = one(documents, "Deployment", "llm-worker")
        (container,) = [
            c for c in deployment["spec"]["template"]["spec"]["containers"]
            if c["name"] == "llm-worker"
        ]
        env = {var["name"]: var.get("value") for var in container["env"]}
        self.assertEqual(env.get("CH_DATABASE"), "otel_traces")


if __name__ == "__main__":
    unittest.main()
