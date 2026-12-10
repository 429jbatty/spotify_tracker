"""Emit marked development examples using real timers and temporary SQLite.

Run from the repository: python -m scripts.observability_demo 2>>/path/to/worker.log
Feed that file through alloy-development.alloy. Provider responses and workflow
decisions below are simulated; no credentials, runtime database, or APIs are used.
The rows and timings are examples, not a correctness test of import/matching policy.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import time
import uuid

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from structlog.contextvars import bound_contextvars

from backend.app.database.engine import get_engine, session_factory_for
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.logging_config import configure_logging
from backend.app.observability import (
    cache_lookup, count, operation, provider_call, record_provider_attempt,
    record, set_fields, stage, wait,
)


@contextmanager
def simulated_fetch(provider, name, *, failed=False):
    """A mocked provider boundary with measured, deliberately short waits."""
    with provider_call(provider, name, attempts_observable=True):
        with wait(provider, name, "pacing"):
            time.sleep(0.015)
        time.sleep(0.025)
        record_provider_attempt(provider, name, status_code=429 if failed else 200, failed=failed)
        if failed:
            with wait(provider, name, "retry"):
                time.sleep(0.025)
            record_provider_attempt(provider, name, timeout=True, failed=True)
            raise TimeoutError("Simulated provider unavailable")
        yield


def store(sessions, ids):
    """Count simulated source effects only after an actual SQLite commit."""
    accepted = 0
    with sessions() as session, stage("persist_acquisition"), listening_write(session):
        for event_id in ids:
            accepted += session.execute(text(
                "INSERT OR IGNORE INTO demo_events (id, resolved) VALUES (:id, 0)"
            ), {"id": event_id}).rowcount
    count("committed_accepted_rows", accepted)
    count("committed_duplicate_rows", len(ids) - accepted)
    count("committed_batch_count")
    set_fields(checkpoint_committed=True)


def resolve(sessions, cause, *, deferred=False, trigger="manual", receipt=None):
    with operation("metadata_resolution", trigger=trigger, import_session_id=receipt,
                   caused_by_operation_id=cause, user_id=900001, scope="profile") as op:
        with stage("select_due", detail=True), sessions() as session:
            ids = list(session.execute(text("SELECT id FROM demo_events WHERE resolved = 0 LIMIT 12")).scalars())
        count("resolution_due_events", len(ids))
        count("resolution_prepared_plans", len(ids))
        with stage("prepare_matches", detail=True):
            count("metadata_budget_used_count")
            cache_lookup("album_metadata", "fresh_positive")
            cache_lookup("album_metadata", "miss")
            cache_lookup("batch_memo", "memo_hit")
            try:
                with simulated_fetch("musicbrainz", "find_album_groups", failed=deferred):
                    pass
            except TimeoutError:
                count("resolution_pending_provider_unavailable", len(ids))
                op.outcome = "deferred"
        with stage("apply_matches", detail=True), sessions() as session, listening_write(session):
            if ids and not deferred:
                session.execute(text("UPDATE demo_events SET resolved = 1 WHERE id <= :high"), {"high": max(ids)})
        count("resolution_applied_plans", len(ids))
        count("resolution_pending_events" if deferred else "resolution_resolved_events", len(ids))
        record("resolution", {"resolution_status": "pending" if deferred else "resolved",
                              "reason": "provider_unavailable" if deferred else "matched_position"},
               event_count=len(ids))
        return op.operation_id


def examples(sessions):
    operations = {}
    with operation("acquisition", trigger="manual", user_id=900001, source_id=900101,
                   source_kind="connection", source_provider="spotify", source_transport="poll") as op:
        with stage("read_snapshot", detail=True), sessions() as session:
            session.execute(text("SELECT count(*) FROM demo_events"))
        with stage("fetch_source", detail=True):
            with simulated_fetch("spotify", "refresh_token"):
                pass
            with simulated_fetch("spotify", "recent_plays"):
                pass
        count("source_rows_seen", 12)
        store(sessions, list(range(1, 13)))
        operations["spotify_acquisition"] = op.operation_id
    operations["successful_resolution"] = resolve(sessions, operations["spotify_acquisition"])

    receipt = 900201
    try:
        with operation("acquisition", trigger="import", user_id=900001, source_id=receipt,
                       source_kind="import", source_provider="spotify", source_transport="upload",
                       import_session_id=receipt) as op:
            operations["zip_catalog_deferred"] = op.operation_id
            count("source_rows_seen", 30)
            store(sessions, list(range(101, 111)))
            store(sessions, list(range(111, 121)))
            try:
                with stage("hydrate_source", detail=True):
                    with simulated_fetch("spotify", "catalog_tracks", failed=True):
                        pass
            except TimeoutError:
                op.outcome = "deferred"
                raise
    except TimeoutError:
        pass
    with operation("acquisition", trigger="recovery", user_id=900001, source_id=receipt,
                   source_kind="import", source_provider="spotify", source_transport="upload",
                   import_session_id=receipt) as op:
        operations["zip_recovery"] = op.operation_id
        count("source_rows_seen", 15)
        store(sessions, list(range(116, 131)))
        set_fields(receipt_total_accepted_rows=30, receipt_total_duplicate_rows=5)
    operations["deferred_resolution"] = resolve(
        sessions, operations["zip_recovery"], deferred=True, trigger="recovery", receipt=receipt,
    )

    with operation("acquisition", trigger="import", user_id=900001, source_id=900202,
                   source_kind="import", source_provider="lastfm", source_transport="poll",
                   import_session_id=900202) as op:
        operations["lastfm_acquisition"] = op.operation_id
        with stage("fetch_source", detail=True):
            for _ in range(2):
                with simulated_fetch("lastfm", "recent_tracks_page"):
                    pass
        with stage("prepare_source", detail=True):
            raw_ids = [*range(201, 207), -1]
            prepared_ids = [item for item in raw_ids if item >= 0]
            count("source_rows_seen", len(raw_ids))
        store(sessions, prepared_ids)
        count("committed_skipped_rows", len(raw_ids) - len(prepared_ids))

    with operation("metadata_refresh", trigger="manual", user_id=900001, album_id=900301) as op:
        operations["manual_refresh"] = op.operation_id
        with stage("prepare_metadata", detail=True):
            with simulated_fetch("musicbrainz", "album_release"):
                pass
        with stage("persist_metadata", detail=True), sessions() as session, listening_write(session):
            session.execute(text("UPDATE demo_events SET resolved = 1 WHERE id = 101"))
        count("refreshed_album_count")

    # Proves the shared layer accepts work without music/profile/source identity.
    with operation("example_maintenance", trigger="operator") as op:
        operations["generic_workflow"] = op.operation_id
        with stage("inspect_local_state", detail=True), sessions() as session:
            rows = session.execute(text("SELECT count(*) FROM demo_events")).scalar_one()
        count("inspected_record_count", rows)
    try:
        with operation("example_maintenance", trigger="operator") as op:
            operations["database_failure"] = op.operation_id
            with stage("inspect_local_state", detail=True), sessions() as session:
                session.execute(text("SELECT count(*) FROM intentionally_missing_demo_table"))
    except SQLAlchemyError:
        pass
    return operations


def main():
    configure_logging()
    run_id = "example_" + uuid.uuid4().hex[:12]
    started_ms = time.time_ns() // 1_000_000
    engine = get_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE demo_events (id INTEGER PRIMARY KEY, resolved INTEGER NOT NULL)"))
        with bound_contextvars(validation_run_id=run_id, simulated=True):
            operations = examples(session_factory_for(engine))
        print(json.dumps({"validation_run_id": run_id, "operations": operations,
                          "from_ms": started_ms - 60_000,
                          "to_ms": time.time_ns() // 1_000_000 + 60_000}, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
