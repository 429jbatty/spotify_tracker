"""Read-only inventory gauges for the scheduled all-profile worker."""

from contextlib import nullcontext
import os
from unittest.mock import patch

from sqlalchemy import event

from backend.app.database.models import User
from backend.app.database.models.listening import SongEvent
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.tracking import backlog, entrypoints
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW
from tests.test_operation_observability import events


class ListeningBacklogTests(ListeningPersistenceFixture):
    def test_full_inventory_matches_worker_eligibility_without_batch_limit(self):
        now = NOW + 90_000_000
        with self.sessions() as session, listening_write(session):
            sources = IngestionSourceRepository(session)
            songs = SongEventRepository(session)
            migrated = sources.require(1, self.source_id)
            migrated.receipt_json = {"legacy_receipt": {"secret": "private-receipt"}}
            live = sources.create(1, provider="spotify", kind="connection", transport="poll",
                                  account_key="private-account", now_us=NOW)
            disabled = sources.create(3, provider="lastfm", kind="import", transport="poll",
                                      account_key="disabled", now_us=NOW)
            ids = self.plays(session, 106, start=NOW - 100_000_000_000)
            for item in ids[:101]:
                songs.resolve(1, item, album_id=None, status="pending")
            songs.resolve(1, ids[101], album_id=None, status="no_match", next_check_us=now)
            songs.resolve(1, ids[102], album_id=None, status="pending", next_check_us=now + 1,
                          explanation={"reason": "provider_unavailable"})
            songs.resolve(1, ids[103], album_id=None, status="conflict")
            songs.resolve(1, ids[104], album_id=None, status="pending")
            session.get(SongEvent, ids[104]).excluded_from_completion = 1
            for user, source_id in ((1, live.id), (2, self.other_source_id), (3, disabled.id)):
                item, = self.plays(session, 1, user_id=user, source_id=source_id)
                songs.resolve(user, item, album_id=None, status="pending", next_check_us=now - 5_000_000,
                              explanation={"reason": "batch_budget"})
            parked_id, = self.plays(session, 1, user_id=1, source_id=live.id, start=NOW - 200_000_000)
            songs.resolve(1, parked_id, album_id=None, status="no_match",
                          explanation={"parked": True})
            session.get(User, 3).is_active = False
            live.connection_state = "disconnected"
            live.generation += 1
            migrated.import_status = "completed"
            migrated.finished_at_us = now

        statements = []
        event.listen(self.engine, "before_cursor_execute", lambda c, cur, sql, *args: statements.append(sql))
        with events() as logs, patch.object(backlog, "utc_us", return_value=now):
            backlog.report_backlog(self.sessions)
        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith("SELECT"))
        total, = [row for row in logs if row["event"] == "listening_backlog_snapshot"]
        self.assertEqual(total["snapshot_unix_seconds"], now // 1_000_000)
        self.assertEqual(total["oldest_due_age_seconds"], 90)
        self.assertEqual(total["oldest_live_retry_age_seconds"], 5)
        self.assertEqual(total["parked_count"], 1)
        self.assertEqual(total["outstanding_count"], 2)
        self.assertEqual(total["untouched_count"], 0)
        self.assertEqual(total["scheduled_count"], 0)
        self.assertEqual(total["retry_due_count"], 2)
        self.assertEqual(total["budget_count"], 2)
        self.assertEqual(total["provider_count"], 0)
        self.assertEqual(total["migrated_count"], 103)
        self.assertEqual(total["live_count"], 1)
        self.assertEqual(total["import_count"], 1)
        with self.sessions() as session:
            due = SongEventRepository(session).due(now_us=now, limit=1000)
            self.assertEqual(total["due_count"], len(due))
        sources = {row["source_id"]: row for row in logs if row["event"] == "listening_backlog_source"}
        self.assertEqual(set(sources), {self.source_id, self.other_source_id, live.id})
        self.assertEqual(sources[self.source_id]["workload"], "migrated")
        self.assertEqual(sources[self.other_source_id]["user_id"], 2)
        self.assertEqual(sources[live.id]["due_count"], 1)
        self.assertNotIn("private-", repr(logs))
        self.assertNotIn("fixture-account", repr(logs))

    def test_empty_worker_emits_zero_after_poll_and_cleared_sources(self):
        with events() as logs, patch.object(entrypoints, "job_session_factory", return_value=nullcontext(self.sessions)):
            self.assertEqual(entrypoints.run_tracking_for_all_users(), [])
        self.assertEqual(logs[-1]["event"], "listening_backlog_snapshot")
        self.assertEqual(logs[-1]["oldest_due_age_seconds"], 0)
        self.assertEqual(logs[-1]["outstanding_count"], 0)
        self.assertEqual(logs[-1]["due_count"], 0)
        self.assertEqual([r["due_count"] for r in logs if r["event"] == "listening_backlog_source"], [0, 0])

    def test_failed_read_keeps_poll_outcome_and_omits_sensitive_exception(self):
        with (
            events() as logs,
            patch.object(entrypoints, "job_session_factory", return_value=nullcontext(self.sessions)),
            patch.object(backlog, "backlog_by_source", side_effect=RuntimeError("private-data")),
        ):
            self.assertEqual(entrypoints.run_tracking_for_all_users(), [])
        self.assertEqual(logs[-1]["event"], "listening_backlog_snapshot_failed")
        self.assertEqual(logs[-1]["error_type"], "RuntimeError")
        self.assertNotIn("listening_backlog_snapshot", [row["event"] for row in logs])
        self.assertNotIn("private-data", repr(logs))

    def test_disabled_measurements_skip_inventory_query(self):
        with patch.dict(os.environ, ALBUMARY_OPERATION_LOGGING_ENABLED="false"), patch.object(
            backlog, "backlog_by_source"
        ) as query:
            backlog.report_backlog(self.sessions)
        query.assert_not_called()
