"""Check host backup publication and monitoring without production services."""

import gzip
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from deploy.host import reliability_metrics as metrics
from deploy.observability import reliability_rules

ROOT = Path(__file__).resolve().parents[1]


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_ignore_incomplete_archives_and_missing_drives(self):
        archive = self.root / "vzdump-lxc-105-2026_12_16-02_32_21.tar.zst"
        archive.write_bytes(b"partial")
        self.assertEqual(metrics.latest(self.root, metrics.CONTAINER), 0)
        archive.with_suffix("").with_suffix(".log").write_text("INFO: Finished Backup of VM 105 (00:03:29)")
        self.assertGreater(metrics.latest(self.root, metrics.CONTAINER), 0)
        (self.root / "albumary-sqlite.20261216-020000.sqlite.gz.partial").touch()
        self.assertEqual(metrics.latest(self.root, metrics.SQLITE), 0)
        with (patch.object(metrics, "MOUNT", self.root), patch.object(metrics, "api_up", return_value=1),
              patch.object(metrics, "disk_free", return_value=100)):
            gauges = metrics.collect()
        self.assertEqual(gauges["container_backup_timestamp_seconds"], 0)
        output = self.root / "health.prom"
        metrics.publish(gauges, output)
        self.assertIn("albumary_api_up 1\n", output.read_text())
        self.assertEqual(output.stat().st_mode & 0o777, 0o644)
        group, = reliability_rules.config()["groups"]
        self.assertEqual(len(group["rules"]), 6)
        for rule in group["rules"]:
            query = rule["data"][0]["model"]["expr"]
            self.assertTrue(any(f"albumary_{name}" in query for name in gauges))
            self.assertEqual(rule["noDataState"], "Alerting")

    def test_api_probe_requires_healthy_json_and_detects_network_errors(self):
        with patch.object(metrics, "urlopen") as request:
            response = request.return_value.__enter__.return_value
            response.status = 200
            for body, expected in [(b'{"status":"healthy"}', 1), (b'{"status":"offline"}', 0), (b"<html>", 0)]:
                response.read.return_value = body
                self.assertEqual(metrics.api_up(), expected)
            self.assertIn("Albumary", request.call_args.args[0].get_header("User-agent"))
            request.side_effect = TimeoutError()
            self.assertEqual(metrics.api_up(), 0)

    def stub(self, name, body):
        path = self.root / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)

    def nightly(self, **overrides):
        self.stub("mountpoint", "exit 0")
        self.stub("pct", """[[ "$*" == "exec 105 -- runuser -u jacob -- flock -w 1800 /opt/spotify_tracker/.deployment.lock "* ]]
shift 11
exec "$@" """)
        self.stub("df", 'echo "${FREE:-10000000000}"')
        if os.uname().sysname != "Linux":
            self.stub("sync", "exit 0")
            self.stub("find", "exit 0")
        env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", BACKUP_MOUNT=str(self.root),
                   ALBUMARY_DB_PATH=str(self.root / "source.sqlite"), **overrides)
        return subprocess.run([ROOT / "deploy/host/albumary-sqlite-backup"], capture_output=True, env=env)

    @unittest.skipUnless(shutil.which("sqlite3"), "requires the production SQLite CLI")
    def test_archive_only_published_after_restore_and_validation(self):
        with sqlite3.connect(self.root / "source.sqlite") as db:
            db.executescript("CREATE TABLE users(id); INSERT INTO users VALUES (5);"
                             "CREATE TABLE alembic_version(revision); INSERT INTO alembic_version VALUES ('0007');")
        result = self.nightly(FREE="100")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Insufficient nightly", result.stderr)
        directory = self.root / "albumary-sqlite"
        self.assertEqual(list(directory.iterdir()), [])
        result = self.nightly()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive, = directory.iterdir()
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        restored = self.root / "check.sqlite"
        restored.write_bytes(gzip.decompress(archive.read_bytes()))
        with sqlite3.connect(restored) as db:
            self.assertEqual(db.execute("SELECT * FROM users").fetchall(), [(5,)])
        with sqlite3.connect(self.root / "source.sqlite") as db:
            db.execute("DROP TABLE users")
        self.assertNotEqual(self.nightly().returncode, 0)
        self.assertEqual(list(directory.iterdir()), [archive])
