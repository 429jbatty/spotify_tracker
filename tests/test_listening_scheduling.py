"""Scheduling against real SQLite receipts and a finite, offline lookup budget."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.app.clients import musicbrainz as mb
from backend.app.database.models.listening import SongEvent
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.listening.scheduling import budget_order
from backend.app.services.metadata.listening_lookup import BatchBudget, LookupDeferred
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW, RELEASE


class SchedulingTests(ListeningPersistenceFixture):
    def test_busy_import_shares_slots_with_live_other_profiles_and_oldest_retries(self):
        with self.sessions() as session, listening_write(session):
            repo = SongEventRepository(session)
            source = IngestionSourceRepository(session).create(
                1, provider="spotify", kind="connection", transport="poll", account_key="live", now_us=NOW)
            live, = self.plays(session, 1, source_id=source.id, prefix="Live")
            other, = self.plays(session, 1, user_id=2, source_id=self.other_source_id)
            imported = self.plays(session, 110)
            for item in [live, other, *imported]:
                repo.resolve(1 if item != other else 2, item, album_id=None, status="pending")
            for i, item in enumerate(imported[:30]):
                repo.resolve(1, item, album_id=None, status="pending", next_check_us=NOW-i)
            batch = repo.due(now_us=NOW, preferred_ids=imported)
            self.assertEqual(len(batch), 100)
            self.assertEqual(batch[0].id, live)
            self.assertIn(other, [row.id for row in batch[:3]])
            self.assertEqual([row.id for row in batch if row.next_check_us], imported[5:30][::-1])
            scoped = repo.due(now_us=NOW, source_id=self.source_id, user_id=1, preferred_ids=[live, other])
            self.assertEqual(len(scoped), 100)
            self.assertEqual({row.ingestion_source_id for row in scoped}, {self.source_id})

    def test_explicit_recovery_respects_ownership_exclusions_terminal_and_future_rows(self):
        with self.sessions() as session, listening_write(session):
            repo = SongEventRepository(session)
            source = IngestionSourceRepository(session).require(1, self.source_id)
            source.receipt_json = {"legacy_receipt": {}}
            ids = self.plays(session, 5)
            other, = self.plays(session, 1, user_id=2, source_id=self.other_source_id)
            repo.resolve(2, other, album_id=None, status="pending")
            repo.resolve(1, ids[0], album_id=None, status="pending")
            repo.resolve(1, ids[1], album_id=None, status="conflict")
            repo.resolve(1, ids[2], album_id=None, status="pending", next_check_us=NOW+1)
            repo.resolve(1, ids[3], album_id=None, status="pending")
            session.get(SongEvent, ids[3]).excluded_from_completion = 1
            session.flush()
            self.assertEqual(repo.due(now_us=NOW, preferred_ids=ids, user_id=1), [])
            selected = repo.requested(1, ids + [other], now_us=NOW)
            self.assertEqual([row.id for row in selected], ids[:1])
            with self.assertRaises(ValueError):
                repo.requested(1, list(range(101)), now_us=NOW)

    def test_parked_plays_wake_for_new_positive_mapping_or_own_correction(self):
        with self.sessions() as session, listening_write(session):
            repo = SongEventRepository(session)
            mappings = RecordingMappingRepository(session)
            manual, shared = self.plays(session, 2)
            for item in (manual, shared):
                repo.resolve(1, item, album_id=None, status="no_match",
                             explanation={"parked": True, "parked_at_us": NOW})
            first, second = (repo.get(1, item).submitted_id for item in (manual, shared))
            mappings.record_manual(2, first, recording_mbid=RELEASE, now_us=NOW+1)
            mappings.record_auto(second, recording_mbid=None, match_type="no_match", now_us=NOW+1)
            self.assertEqual(repo.due(now_us=NOW+2), [])
            mappings.record_manual(1, first, recording_mbid=RELEASE, now_us=NOW+2)
            mappings.record_auto(second, recording_mbid=RELEASE, match_type="exact_match", now_us=NOW+2)
            self.assertEqual({row.id for row in repo.due(now_us=NOW+3)}, {manual, shared})

    def test_lookup_capacity_is_reserved_and_borrowed_in_both_directions(self):
        for fresh, retries, expected in ((75, 25, 18), (2, 98, 2), (99, 1, 23)):
            budget = BatchBudget()
            inputs = [SimpleNamespace(next_check_us=None)] * fresh + [SimpleNamespace(next_check_us=NOW)] * retries
            remote = Mock()
            for i, event in enumerate(budget_order(inputs, budget)):
                if budget.remaining:
                    budget.fetch(remote, i, event.next_check_us)
            self.assertEqual(remote.call_count, 24)
            self.assertEqual(sum(call.args[1] is None for call in remote.call_args_list), expected)

    def test_resolution_recovers_once_per_pass_without_retrying_a_throttled_key(self):
        budget = BatchBudget(limit=4, allow_503_recovery=True)
        with patch.object(mb, "_rate_limited_request"), patch.object(mb.requests, "get") as get:
            get.side_effect = [Mock(status_code=503, headers={"Retry-After": "1"}),
                               Mock(status_code=404, headers={}), Mock(status_code=503, headers={})]
            for _ in range(2):
                with self.assertRaises(mb.TemporaryThrottle):
                    budget.fetch(mb._perform_listening_request, "release", mbid="first")
            self.assertIsNone(budget.fetch(mb._perform_listening_request, "release", mbid="second"))
            with self.assertRaises(mb.TemporaryThrottle):
                budget.fetch(mb._perform_listening_request, "release", mbid="third")
            with self.assertRaisesRegex(LookupDeferred, "provider_cooldown"):
                budget.fetch(mb._perform_listening_request, "release", mbid="fourth")
            self.assertEqual(get.call_count, 3)
        self.assertEqual(budget.remaining, 1)

    def test_rate_limit_stops_new_requests_until_next_batch(self):
        for status, headers, recovery in ((429, {}, True), (503, {"Retry-After": "30"}, True),
                                         (503, {}, False), (502, {}, True)):
            with self.subTest(status=status, recovery=recovery), patch.object(mb, "_rate_limited_request"), \
                    patch.object(mb.requests, "get") as get:
                budget = BatchBudget(allow_503_recovery=recovery)
                get.return_value.status_code = status
                get.return_value.headers = headers
                with self.assertRaises(mb.ProviderOutage):
                    budget.fetch(mb._perform_listening_request, "release")
                with self.assertRaisesRegex(LookupDeferred, "provider_cooldown"):
                    budget.fetch(mb._perform_listening_request, "recording")
                self.assertEqual(get.call_count, 1)
