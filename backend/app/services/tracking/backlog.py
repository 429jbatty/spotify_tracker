"""Best-effort backlog gauges outside the measured scheduled poll operation."""

from time import perf_counter

from backend.app.database.repositories.listening.backlog import backlog_by_source
from backend.app.observability.operations import emit, logging_enabled
from backend.app.services.listening.plays import utc_us
from .models import OpenSession


def report_backlog(open_session: OpenSession) -> None:
    """Close the read session before emitting compact source and global gauges."""
    if not logging_enabled():
        return
    try:
        started = perf_counter()
        now_us = utc_us()
        with open_session() as session:
            rows = backlog_by_source(session, now_us)
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        counts = dict(outstanding_count=0, untouched_count=0, retry_due_count=0, scheduled_count=0,
                      budget_count=0, provider_count=0, due_count=0, parked_count=0, migrated_count=0)
        workloads = dict(import_count=0, live_count=0)
        oldest_age = 0
        live_retry_age = 0
        for row in rows:
            fields = dict(row)
            if row.workload == "migrated":
                fields["migrated_count"] = fields["outstanding_count"]
                for key in ("outstanding_count", "untouched_count", "retry_due_count",
                            "scheduled_count", "budget_count", "provider_count"):
                    fields[key] = 0
                fields["oldest_us"] = fields["oldest_retry_us"] = None
            else:
                fields["migrated_count"] = 0
            oldest = fields.pop("oldest_us")
            oldest_retry = fields.pop("oldest_retry_us")
            retry_age = max(0, (now_us - oldest_retry) // 1_000_000) if oldest_retry is not None else 0
            if row.workload == "live":
                live_retry_age = max(live_retry_age, retry_age)
            age = max(0, (now_us - oldest) // 1_000_000) if oldest is not None else 0
            oldest_age = max(oldest_age, age)
            fields["due_count"] = fields["untouched_count"] + fields["retry_due_count"]
            for key in counts:
                counts[key] += fields[key]
            if row.workload != "migrated":
                workloads[f"{row.workload}_count"] += row.outstanding_count
            emit("listening_backlog_source", snapshot_unix_seconds=now_us // 1_000_000,
                 oldest_due_age_seconds=age, **fields)
        emit("listening_backlog_snapshot", snapshot_unix_seconds=now_us // 1_000_000,
             oldest_due_age_seconds=oldest_age, oldest_live_retry_age_seconds=live_retry_age,
             snapshot_duration_ms=elapsed_ms, **counts, **workloads)
    except Exception as exc:
        # Never convert missing measurements into a misleading zero or a failed poll.
        emit("listening_backlog_snapshot_failed", error_type=type(exc).__name__)
