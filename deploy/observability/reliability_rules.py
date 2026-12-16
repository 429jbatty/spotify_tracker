"""Render Grafana provisioning JSON for the independent Proxmox health collector."""

import json

TARGET = '{job="node-exporter",host="proxmox"}'
GIB = 1024**3
HOUR = 3600


def rule(uid, title, expr, comparison, limit, hold, summary, severity="warning"):
    # Instant queries already yield one number per monitored host.
    return {
        "uid": "albumary-" + uid, "title": "Albumary · " + title,
        "condition": "B", "for": hold, "noDataState": "Alerting", "execErrState": "Error",
        "labels": {"app": "albumary", "environment": "production", "severity": severity},
        "annotations": {"summary": summary},
        "data": [
            {"refId": "A", "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": "prometheus",
             "model": {"refId": "A", "expr": expr, "instant": True, "range": False,
                       "datasource": {"type": "prometheus", "uid": "prometheus"}}},
            {"refId": "B", "relativeTimeRange": {"from": 0, "to": 0}, "datasourceUid": "__expr__",
             "model": {"refId": "B", "type": "threshold", "expression": "A",
                       "datasource": {"type": "__expr__", "uid": "__expr__"},
                       "conditions": [{"type": "query", "query": {"params": ["B"]},
                                       "operator": {"type": "and"}, "reducer": {"type": "last", "params": []},
                                       "evaluator": {"type": comparison, "params": [limit]}}]}},
        ],
    }


def config():
    disk = "albumary_disk_available_bytes" + TARGET
    rules = [
        rule("api-unavailable", "Public API unavailable", "albumary_api_up" + TARGET, "lt", 1, "2m",
             "Check the public API, deployment status and CT 105 services.", "critical"),
        rule("probe-stale", "Host probe stale", "time() - albumary_probe_timestamp_seconds" + TARGET,
             "gt", 180, "0s", "Check the Proxmox reliability timer and node exporter.", "critical"),
        rule("disk-low", "Disk space low", disk, "lt", 8 * GIB, "5m",
             "Archive older verified backups before the next deployment."),
        rule("disk-critical", "Disk space critical or unavailable", disk, "lt", 5 * GIB, "0s",
             "Check CT 105 and free space for the next SQLite snapshot.", "critical"),
    ]
    for kind, name in (("sqlite", "SQLite"), ("container", "Proxmox container")):
        rules.append(rule(kind + "-overdue", name + " backup overdue",
                          f"time() - albumary_{kind}_backup_timestamp_seconds" + TARGET,
                          "gt", 36 * HOUR, "0s", f"Check the USB mount and the last successful {name} backup."))
    group = {"orgId": 1, "name": "Deployment reliability", "folder": "Albumary",
             "interval": "1m", "rules": rules}
    return {"apiVersion": 1, "groups": [group]}


if __name__ == "__main__":
    print(json.dumps(config(), indent=2))
