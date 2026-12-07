"""Receipt-scoped actionable conflict review and exclusion."""

from types import SimpleNamespace
from unittest.mock import patch

from backend.app.database.models.listening import SongEvent
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.services.imports.review import conflicts, dismiss
from tests.listening_persistence_fixture import ListeningPersistenceFixture


class ImportConflictReviewTests(ListeningPersistenceFixture):
    def test_review_is_scoped_and_dismiss_preserves_report(self):
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, count=2)
            event = s.get(SongEvent, ids[0])
            event.resolution_status = "conflict"
            event.resolution_json = {"reason": "identity_conflict"}
            original = event.original_report_json
            pending = s.get(SongEvent, ids[1])
            pending.resolution_status = "pending"
        with self.sessions() as s:
            rows = conflicts(s, 1, self.source_id)
            self.assertEqual([row.event_id for row in rows], [ids[0]])
            self.assertEqual(rows[0].precision, "timestamp")
            self.assertIsNotNone(rows[0].listened_at)
            with self.assertRaises(KeyError):
                conflicts(s, 2, self.source_id)
        with self.sessions() as s, patch("backend.app.services.imports.review.require_current_profile"):
            with self.assertRaises(KeyError):
                dismiss(s, SimpleNamespace(profile_id=2), self.source_id, ids[0])
            dismiss(s, SimpleNamespace(profile_id=1), self.source_id, ids[0])
        with self.sessions() as s:
            self.assertEqual(conflicts(s, 1, self.source_id), [])
            saved = s.get(SongEvent, ids[0])
            self.assertTrue(saved.excluded_from_completion)
            self.assertEqual(saved.original_report_json, original)

    def test_migrated_candidate_dismisses_owned_unsealed_evidence_only(self):
        from backend.app.database.models.listening import IngestionSource
        from backend.app.services.imports.review import dismiss_legacy
        with self.sessions() as s, listening_write(s):
            ids = self.plays(s, count=1)
            source = s.get(IngestionSource, self.source_id)
            candidate = {"review_ref": f"legacy:{source.id}:77", "artist": "Artist", "album": "Album",
                         "track": "Song 1", "song_event_ids": ids, "listened_at": "2024-08-01",
                         "match_status": "candidate_review", "error_message": "Album tracks were unavailable."}
            other_candidate = {**candidate, "review_ref": f"legacy:{source.id}:78",
                               "listened_at": "2024-09", "song_event_ids": [], "match_status": "review"}
            source.progress_json = {**source.progress_json, "legacy_review_candidates": [candidate, other_candidate]}
        with self.sessions() as s:
            first, second = conflicts(s, 1, self.source_id)
            self.assertEqual(first.review_ref, f"legacy:{self.source_id}:77")
            self.assertEqual((first.listened_at, first.precision), ("2024-08-01", "date"))
            self.assertEqual((second.listened_at, second.precision), ("2024-09", "month"))
            self.assertEqual((first.match_status, second.match_status), ("candidate_review", "review"))
            self.assertEqual(first.diagnostic, "Album tracks were unavailable.")
        with self.sessions() as s, patch("backend.app.services.imports.review.require_current_profile"):
            dismiss_legacy(s, SimpleNamespace(profile_id=1), self.source_id, 77)
        with self.sessions() as s:
            self.assertEqual([item.review_ref for item in conflicts(s, 1, self.source_id)],
                             [f"legacy:{self.source_id}:78"])
            self.assertTrue(s.get(SongEvent, ids[0]).excluded_from_completion)
            self.assertEqual(s.get(IngestionSource, self.source_id).progress_json["legacy_review_candidates"],
                             [other_candidate])
