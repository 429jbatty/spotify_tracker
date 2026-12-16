"""Exercise file provisioning locally without an SSH connection or a live Grafana."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1] / "deploy/observability"


class BacklogProvisioningTest(unittest.TestCase):
    def test_staging_is_separate_and_preserves_default_operations_update(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            dashboards = base / "albumary-dashboards"
            dashboards.mkdir()
            (base / "provisioning").mkdir()
            ssh = base / "ssh"
            ssh.write_text("""#!/usr/bin/env python3
import os, shlex, sys
parts = shlex.split(sys.argv[2])
assert parts[:6] == ['pct','exec','108','--','sh','-c']
script = parts[6].replace('/opt/monitoring/grafana', os.environ['STAGE'])
os.execl('/bin/sh', 'sh', '-c', script)
""")
            ssh.chmod(0o755)
            env = dict(os.environ, PATH=folder + os.pathsep + os.environ["PATH"], STAGE=folder)

            def stage(*args):
                return subprocess.run(
                    [ROOT / "update-dashboard.sh", "example", "108", *args],
                    env=env, capture_output=True, text=True,
                )

            for args, target, resource in [
                ([], dashboards / "albumary-operations.json", "dashboards"),
                (["backlog"], dashboards / "albumary-backlog.json", "dashboards"),
                (["alerts"], base / "provisioning/alerting/albumary-backlog.json", "alerting"),
            ]:
                result = stage(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_bytes(), (ROOT / "grafana" / resource / target.name).read_bytes())
            result = stage("reliability")
            self.assertEqual(result.returncode, 0, result.stderr)
            health = json.loads((base / "provisioning/alerting/albumary-reliability.json").read_text())
            self.assertEqual(health["groups"][0]["name"], "Deployment reliability")
            self.assertEqual(stage("../invalid").returncode, 2)

    def test_rules_distinguish_absence_volume_and_stalls(self):
        config = json.loads((ROOT / "grafana/alerting/albumary-backlog.json").read_text())
        group, = config["groups"]
        rules = {r["uid"]: r for r in group["rules"]}
        for rule in rules.values():
            query, threshold = rule["data"]
            self.assertEqual(query["datasourceUid"], "albumary-loki")
            self.assertIn('environment="production"', query["model"]["expr"])
            self.assertEqual(query["model"]["queryType"], "instant")
            self.assertEqual(rule["condition"], threshold["refId"])
            self.assertEqual(threshold["model"]["expression"], query["refId"])
            self.assertEqual(rule["execErrState"], "Error")
        poll = rules["albumary-poll-missing"]["data"][0]["model"]["expr"]
        self.assertIn('event="poll_batch_completed"', poll)
        self.assertNotIn("snapshot", poll)
        missing = rules["albumary-backlog-missing"]["data"]
        self.assertIn("or vector(0)", missing[0]["model"]["expr"])
        self.assertEqual(missing[1]["model"]["conditions"][0]["evaluator"], {"type": "lt", "params": [1]})
        self.assertIn("last_over_time", rules["albumary-backlog-large"]["data"][0]["model"]["expr"])
        stalled = rules["albumary-backlog-stalled"]["data"][0]["model"]["expr"]
        self.assertIn("unwrap due_count", stalled)
        self.assertIn("resolution_resolved_events", stalled)
        source = rules["albumary-import-stalled"]["data"][0]["model"]["expr"]
        self.assertIn('workload="import"', source)
        self.assertIn("by (user_id,source_id)", source)
        self.assertIn("unwrap untouched_count", source)
