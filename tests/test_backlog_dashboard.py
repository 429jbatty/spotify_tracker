"""Protect the distinction between durable snapshot gauges and workflow activity."""

from collections import Counter
import json
from pathlib import Path
import re
import unittest


DASHBOARDS = Path(__file__).resolve().parents[1] / "deploy/observability/grafana/dashboards"


class BacklogDashboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resource = json.loads((DASHBOARDS / "albumary-backlog.json").read_text())
        cls.spec = cls.resource["spec"]
        cls.queries = [
            entry["spec"]["query"]
            for panel in cls.spec["elements"].values()
            for entry in panel["spec"]["data"]["spec"]["queries"]
        ]
        cls.expressions = [query["spec"]["expr"] for query in cls.queries]

    def test_provisioned_dashboard_renders_each_panel_without_overlap(self):
        self.assertEqual(self.resource["metadata"]["name"], "albumary-backlog")
        self.assertEqual(self.resource["apiVersion"], "dashboard.grafana.app/v2")
        used, visible = set(), []
        for item in self.spec["layout"]["spec"]["items"]:
            box = item["spec"]
            visible.append(box["element"]["name"])
            right = box["x"] + box["width"]
            self.assertLessEqual(right, 24)
            for x in range(box["x"], right):
                for y in range(box["y"], box["y"] + box["height"]):
                    self.assertNotIn((x, y), used)
                    used.add((x, y))
        self.assertCountEqual(visible, self.spec["elements"].keys())

    def test_snapshot_gauges_have_bounded_freshness_and_never_sum_or_fake_zero(self):
        self.assertIn("environment", [v["spec"]["name"] for v in self.spec["variables"]])
        gauges = Counter()
        for query in self.queries:
            self.assertEqual(query["datasource"]["name"], "albumary-loki")
            expr = query["spec"]["expr"]
            self.assertIn('environment="$environment"', expr)
            if "listening_backlog_" not in expr:
                continue
            self.assertIn('service="worker"', expr)
            self.assertNotIn("vector(0)", expr)
            self.assertNotIn("sum", expr)
            self.assertEqual(expr.count("last_over_time("), expr.count("unwrap "))
            if "outstanding_count" in expr or "snapshot_unix_seconds" not in expr:
                self.assertIn("[30m]", expr)
            if "listening_backlog_source" in expr:
                for key in ("user_id", "source_id", "workload"):
                    self.assertIn("{{." + key + "}}", expr)
            else:
                gauges.update(re.findall(r"unwrap (\w+)", expr))
        self.assertTrue({"outstanding_count", "due_count", "untouched_count", "oldest_due_age_seconds",
                         "retry_due_count", "scheduled_count", "budget_count", "provider_count",
                         "migrated_count", "parked_count", "oldest_live_retry_age_seconds",
                         "import_count", "live_count", "snapshot_unix_seconds"} <= gauges.keys())

    def test_live_retry_alert_uses_overdue_age_and_existing_routing(self):
        path = DASHBOARDS.parent / "alerting/albumary-backlog.json"
        rules = json.loads(path.read_text())["groups"][0]["rules"]
        rule, = [r for r in rules if r["uid"] == "albumary-live-retry-overdue"]
        self.assertIn('environment="production"', rule["data"][0]["model"]["expr"])
        self.assertIn("unwrap oldest_live_retry_age_seconds", rule["data"][0]["model"]["expr"])
        self.assertEqual(rule["data"][1]["model"]["conditions"][0]["evaluator"]["params"], [86400])
        self.assertEqual(rule["for"], "1h")
        self.assertEqual(rule["labels"]["severity"], "warning")

    def test_eta_requires_net_decline_and_activity_uses_observed_calls(self):
        eta, = [expr for expr in self.expressions if "offset" in expr]
        self.assertEqual(eta.count("offset 6h"), 2)
        self.assertEqual(eta.count("unwrap snapshot_unix_seconds"), 2)
        self.assertEqual(eta.count("unwrap outstanding_count"), 3)
        self.assertIn("> 0", eta)
        for field in ("resolution_resolved_events", "call_count", "failed_call_count"):
            expr, = [e for e in self.expressions if "unwrap " + field + " " in e]
            self.assertIn('operation_type="metadata_resolution"', expr)
            self.assertIn("sum_over_time(", expr)
            self.assertIn("[1h]", expr)
            if field.endswith("call_count"):
                self.assertIn('remote_provider="musicbrainz"', expr)
