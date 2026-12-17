"""Receipt progress reflects durable play states and bounded preview evidence."""

from unittest.mock import patch

from backend.app.clients import lastfm as lastfm_client
from backend.app.clients.lastfm import LastfmFetchResult
from backend.app.database.models.listening import IngestionSource, SongEvent
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository
from backend.app.schemas import ImportPreviewRequest
from backend.app.services.imports import lastfm
from backend.app.services.imports.acquisition_receipts import receipt_summary
from tests.listening_persistence_fixture import ListeningPersistenceFixture, NOW, RELEASE
from tests.test_listening_ingestion import Interrupted, ListeningIngestionFixture, scrobble


class ReceiptMatchingProgressTests(ListeningPersistenceFixture):
    def test_progress_is_scoped_and_classifies_all_retained_states(self):
        with self.sessions() as session, listening_write(session):
            ids = self.plays(session, 8)
            songs = SongEventRepository(session)
            songs.resolve(1, ids[0], album_id=None, status="pending")
            songs.resolve(1, ids[1], album_id=None, status="no_match", next_check_us=NOW)
            songs.resolve(1, ids[2], album_id=None, status="pending", next_check_us=NOW + 1,
                          explanation={"reason": "provider_cooldown"})
            songs.resolve(1, ids[3], album_id=None, status="no_match", explanation={"parked": True, "parked_at_us": NOW - 1})
            songs.resolve(1, ids[4], album_id=None, status="conflict")
            songs.resolve(1, ids[5], album_id=None, status="pending")
            session.get(SongEvent, ids[5]).excluded_from_completion = 1
            self.plays(session, 1, user_id=2, source_id=self.other_source_id)
        with self.sessions() as session, patch("backend.app.services.imports.acquisition_receipts.utc_us", return_value=NOW):
            summary = receipt_summary(session.get(IngestionSource, self.source_id)).summary
            self.assertEqual(summary.matching.model_dump(), {
                "resolved": 2, "ready": 2, "waiting": 1, "parked": 1, "review": 1, "provider_delayed": True,
            })
            _, _, other = SongEventRepository(session).receipt_outcomes(2, self.source_id, now_us=NOW)
            self.assertEqual(sum(other.values()), 0)
            source = session.get(IngestionSource, self.source_id)
            source.receipt_json = {"legacy_receipt": {}}
            self.assertIsNone(receipt_summary(source).summary.matching)
        with self.sessions() as session, listening_write(session):
            submitted = session.get(SongEvent, ids[3]).submitted_id
            RecordingMappingRepository(session).record_manual(1, submitted, recording_mbid=RELEASE, now_us=NOW + 1)
        with self.sessions() as session, patch("backend.app.services.imports.acquisition_receipts.utc_us", return_value=NOW + 2):
            matching = receipt_summary(session.get(IngestionSource, self.source_id)).summary.matching
            self.assertEqual((matching.ready, matching.parked), (4, 0))


class PreviewProgressTests(ListeningIngestionFixture):
    def test_preview_counts_raw_sample_and_explicit_total(self):
        rows = [scrobble("Valid"), {"name": "Now playing", "@attr": {"nowplaying": "true"}}]
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, 500, 500)):
            response = lastfm.preview_import(self.profile, self.sessions, ImportPreviewRequest(source="lastfm", lastfm_username="Fixture"))
        self.assertEqual(response.summary.total_rows, 500)
        self.assertEqual(response.summary.reported_total, 500)
        self.assertEqual(response.summary.preview_rows, 2)
        self.assertEqual(response.summary.valid_rows, 1)
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult(rows, 500)):
            response = lastfm.preview_import(self.profile, self.sessions, ImportPreviewRequest(source="lastfm", lastfm_username="Fixture"))
        self.assertIsNone(response.summary.reported_total)

    def test_receipt_reports_explicit_zero_while_acquisition_is_active(self):
        receipt = self.queue_lastfm()
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult([], 0, 0)):
            with patch("backend.app.services.imports.entrypoints.pending_import_events", side_effect=Interrupted()):
                with self.assertRaises(Interrupted):
                    self.run_import(receipt)
        with self.sessions() as session:
            view = receipt_summary(session.get(IngestionSource, receipt))
            self.assertEqual(view.status, "running")
            self.assertEqual(view.summary.reported_total, 0)

    def test_only_provider_total_is_reported_when_page_count_is_estimated(self):
        page = {"recenttracks": {"track": [scrobble("sample")], "@attr": {"totalPages": "2", "perPage": "200"}}}
        with patch.object(lastfm_client, "_fetch_lastfm_page", return_value=page):
            result = lastfm_client.fetch_lastfm_recent_tracks("fixture", "key", None, max_pages=1)
        self.assertEqual(result.total_available, 400)
        self.assertIsNone(result.reported_total)
        page["recenttracks"]["@attr"]["total"] = "0"
        with patch.object(lastfm_client, "_fetch_lastfm_page", return_value=page):
            result = lastfm_client.fetch_lastfm_recent_tracks("fixture", "key", None, max_pages=1)
        self.assertEqual(result.reported_total, 0)
