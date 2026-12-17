"""Run the shipped-SQL CI check against valid and conflicting view changes."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SQL_DIR = ROOT / "charts/ao-data-platform/sql"


class SchemaSqlLintTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="schema-sql-lint-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sql = self.root / "charts/ao-data-platform/sql"
        shutil.copytree(SQL_DIR, self.sql)
        config = yaml.safe_load((ROOT / ".circleci/config.yml").read_text())
        self.command = next(
            step["run"]["command"]
            for step in config["jobs"]["lint"]["steps"]
            if isinstance(step, dict)
            and isinstance(step.get("run"), dict)
            and step["run"]["name"] == "Schema SQL is clustered-only"
        )

    def lint(self):
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", self.command],
            cwd=self.root,
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_shipped_schema_passes(self):
        result = self.lint()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_duplicate_query_replacements_are_rejected(self):
        for name in (
            "0040_spans_normalized_mv_cost_inputs.sql",
            "0043_spans_view_user_name.sql",
        ):
            with self.subTest(file=name):
                duplicate = self.sql / "0050_duplicate_view.sql"
                duplicate.write_text((self.sql / name).read_text())
                result = self.lint()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("More than one live", result.stdout)
                duplicate.unlink()

    def test_comment_only_predecessor_does_not_count(self):
        previous = self.sql / "0043_spans_view_user_name.sql"
        replacement = previous.read_text()
        (self.sql / "0050_spans_view.sql").write_text(replacement)
        previous.write_text(
            "\n".join("-- " + line for line in replacement.splitlines())
        )
        result = self.lint()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_plain_view_replacement_spacing_and_case_do_not_hide_duplicates(self):
        replacement = (self.sql / "0043_spans_view_user_name.sql").read_text()
        (self.sql / "0050_duplicate_view.sql").write_text(
            replacement.replace("CREATE OR REPLACE VIEW", "CREATE  or\tREPLACE   view")
        )
        result = self.lint()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("More than one live", result.stdout)

    def test_different_plain_views_may_each_have_a_replacement(self):
        replacement = (self.sql / "0043_spans_view_user_name.sql").read_text()
        (self.sql / "0050_other_view.sql").write_text(
            replacement.replace(
                "CREATE OR REPLACE VIEW otel_traces.spans ",
                "CREATE OR REPLACE VIEW otel_traces.other_view ",
            )
        )
        result = self.lint()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
