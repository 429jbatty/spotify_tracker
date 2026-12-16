"""Retry policy for resolution decisions and incomplete provider searches."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from backend.app.database.repositories.recording_mapping_repository import DAY_US, RecordingState
from backend.app.services.listening.resolution import _plan_event
from backend.app.services.listening.scheduling import BUDGET_RETRY_US, schedule_retry
from backend.app.services.metadata.listening_lookup import LookupDeferred
from backend.app.services.metadata.reference import SongEvidence


class ResolutionRetryTests(TestCase):
    def test_only_completed_misses_advance_to_parking(self):
        event = SimpleNamespace(explanation={})
        for days in (1, 7, 30):
            miss = {"reason": "album_not_found"}
            self.assertEqual(schedule_retry(event, "no_match", miss, 100), 100 + days * DAY_US)
            event.explanation = miss
        for reason in ("batch_budget", "reference_candidates_truncated", "provider_cooldown", "album_not_found"):
            waiting = {"reason": reason}
            self.assertIsNotNone(schedule_retry(event, "pending", waiting, 100, cached_miss=True))
            self.assertEqual(waiting["retry_count"], 3)
            event.explanation = waiting
        final = {"reason": "album_not_found"}
        self.assertIsNone(schedule_retry(event, "no_match", final, 100))
        self.assertTrue(final["parked"])
        self.assertEqual(final["parked_at_us"], 100)
        event.explanation = final
        self.assertEqual(schedule_retry(event, "no_match", {"reason": "album_not_found"}, 100), 100 + DAY_US)

    def test_interleaved_outages_and_different_misses_still_reach_parking(self):
        event = SimpleNamespace(explanation={})
        for reason, delay in (
            ("album_not_found", DAY_US),
            ("provider_unavailable", 600_000_000),
            ("batch_budget", BUDGET_RETRY_US),
            ("provider_unavailable", 1_800_000_000),
            ("competing_release_groups", 7 * DAY_US),
            ("provider_unavailable", 600_000_000),
            ("position_not_established", 30 * DAY_US),
            ("album_not_found", None),
        ):
            decision = {"reason": reason}
            self.assertEqual(schedule_retry(event, "pending", decision, 0), delay)
            event.explanation = decision
        self.assertTrue(decision["parked"])

    def test_provider_wait_caps_without_parking(self):
        event = SimpleNamespace(explanation={})
        for delay in (600, 1800, 7200, 21600, 21600):
            outage = {"reason": "provider_unavailable"}
            self.assertEqual(schedule_retry(event, "pending", outage, 100), 100 + delay * 1_000_000)
            event.explanation = outage
        self.assertIsNone(schedule_retry(event, "resolved", {"reason": "matched_position"}, 100))

    def test_incomplete_recording_search_does_not_park_album_miss(self):
        event = SimpleNamespace(explanation={"reason": "album_not_found", "retry_count": 3},
            mapping=RecordingState(None, None, None, None, 0, None, None), submitted_id="song",
            query=object(), duration_ms=None, user_id=1, listened_at_us=1, next_check_us=None)
        lookup = SimpleNamespace(reference_scan={}, budget=object(), catalog=SimpleNamespace(dependencies=lambda: ()))
        report = (object(), SongEvidence("Song", "Artist", None, None), None)
        with patch("backend.app.services.listening.resolution._search_album", return_value=(None, "no_match", "album_not_found")), \
             patch("backend.app.services.listening.resolution.find_recording", side_effect=LookupDeferred("batch_budget")):
            plan = _plan_event(event, report, lookup, {}, {}, 100)
        assert plan.status == "pending"
        assert plan.explanation["reason"] == "batch_budget"
        assert plan.explanation["retry_count"] == 3
        assert plan.next_check_us == 100 + BUDGET_RETRY_US
        assert "parked" not in plan.explanation
