"""Exercise workflow composition, exact dispatch, and resumption on real SQLite."""

from contextlib import nullcontext
from unittest.mock import Mock, patch
from uuid import UUID

from sqlalchemy import text

from backend.app.clients.spotify_catalog import SpotifyCatalogTrack
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services import spotify_oauth_service
from backend.app.services.imports import entrypoints, lastfm, spotify as zip_import
from backend.app.clients.lastfm import LastfmFetchResult
from backend.app.services.listening.plays import utc_us
from backend.app.services.tracking import entrypoints as poll_jobs, spotify as workflow
from backend.app.services.tracking.entrypoints import poll_connections
from backend.app.services.tracking.models import PollAcquisition, ScheduledPollTarget
from backend.app.services.tracking.spotify import TrackingConflict
from tests.test_listening_ingestion import Interrupted, ListeningIngestionFixture, poll_play, scrobble, zip_play


class ListeningConnectorContractTests(ListeningIngestionFixture):
    def test_archive_acquired_resume_releases_artifact_without_opening_archive(self):
        receipt, artifact = self.queue_zip([zip_play("Accepted")])
        with patch.object(zip_import.SpotifyZipImport, "release_artifact", side_effect=Interrupted):
            with self.assertRaises(Interrupted):
                self.run_import(receipt.import_session_id)
        self.assertTrue(artifact.is_file())
        self.assertEqual(self.source(receipt.import_session_id).progress_json["phase"], "acquired")
        self.assertEqual(len(self.events()), 1)
        with (
            patch.object(zip_import, "_stream_rows") as reader,
            patch.object(entrypoints, "_finish_acquisition", side_effect=Interrupted),
        ):
            with self.assertRaises(Interrupted):
                self.run_import(receipt.import_session_id)
        self.assertFalse(artifact.exists())
        reader.assert_not_called()
        with patch.object(zip_import, "_stream_rows") as reader:
            self.assertEqual(self.run_import(receipt.import_session_id).status, "completed")
        reader.assert_not_called()
        self.assertEqual(len(self.events()), 1)

    def test_archive_catalog_cache_is_run_local_and_provider_work_has_no_sql_transaction(self):
        raw = zip_play(None)
        uri = raw["spotify_track_uri"]
        second_play = {**raw, "ts": "2026-01-02T12:00:01Z"}
        first, _ = self.queue_zip([raw, second_play])
        second, _ = self.queue_zip([raw, second_play])
        with self.sessions() as session:
            def missing_track(uris):
                self.assertFalse(session.in_transaction())
                return {uri: None}

            with (
                patch.object(zip_import, "ZIP_BATCH_ROWS", 1),
                patch.object(zip_import, "resolve_tracks_by_uri", side_effect=missing_track) as resolve,
            ):
                for receipt in (first, second):
                    summary = entrypoints.run_import_session(session, receipt.import_session_id).summary
                    self.assertEqual(summary.failed_rows, 2)
            self.assertEqual(resolve.call_count, 2)
            self.assertEqual([call.args for call in resolve.call_args_list], [([uri],), ([uri],)])

    def test_archive_probe_rejects_a_caller_owned_transaction(self):
        with self.sessions() as session:
            session.execute(text("SELECT 1"))
            probe = zip_import.spotify_zip_import(session).preparer.probe_replays
            with self.assertRaisesRegex(RuntimeError, "idle worker session"):
                probe(None, [])
            self.assertTrue(session.in_transaction())

    def test_disappeared_archive_replay_rolls_back_and_reprepares_before_writing(self):
        raw = zip_play(None)
        uri = raw["spotify_track_uri"]
        result, _ = self.queue_zip([zip_play("Native"), raw])
        hydrated = SpotifyCatalogTrack(
            track_uri=uri, track_id="abc123", track_name="Hydrated", album_id=None,
            album_name=None, album_artist_name=None, album_total_tracks=None, album_type=None, disc_number=None,
            track_number=None, album_images=[], album_release_date=None, raw_payload={"artists": [{"name": "Artist"}]},
        )
        with (
            patch.object(SongEventRepository, "replayed", side_effect=[object(), None]) as replay,
            patch.object(zip_import, "resolve_tracks_by_uri", return_value={uri: hydrated}) as resolve,
        ):
            self.assertEqual(self.run_import(result.import_session_id).summary.new_event_rows, 2)
        self.assertEqual(replay.call_count, 2)
        resolve.assert_called_once_with([uri])
        self.assertEqual(self.source(result.import_session_id).progress_json["counts"]["seen"], 2)
        self.assertEqual(len(self.events()), 2)

    def test_import_dispatch_requires_supported_kind_provider_and_transport(self):
        with self.sessions() as session, listening_write(session):
            unexpected = IngestionSourceRepository(session).create(
                1, provider="spotify", kind="import", transport="poll", account_key="fixture", now_us=utc_us(),
            ).id
        with self.sessions() as session:
            self.assertNotIn(unexpected, entrypoints.resumable_import_session_ids(session))
        with self.assertRaises(KeyError):
            self.run_import(unexpected)

    def test_queued_poll_rejects_same_account_reconnect_before_client_creation(self):
        connection = self.source(self.connect())
        selected = ScheduledPollTarget(
            connection.user_id, connection.id, connection.provider, connection.transport,
            connection.incarnation, connection.generation,
        )
        with self.sessions() as session:
            spotify_oauth_service.disconnect_profile(session, self.profile)
        self.assertEqual(self.connect(), connection.id)
        current = self.source(connection.id)
        self.assertEqual(current.incarnation, connection.incarnation)
        self.assertGreater(current.generation, selected.generation)
        with patch.object(workflow, "create_user_spotify_client") as client, self.assertRaises(TrackingConflict):
            workflow.spotify_poll(self.sessions).poll(selected)
        client.assert_not_called()

    def test_scheduled_poll_rechecks_owner_after_provider_work(self):
        self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"

        def transfer_owner():
            with self.engine.begin() as connection:
                connection.exec_driver_sql("UPDATE users SET owner_account_id=NULL WHERE id=1")
            return [poll_play("Stale")]

        client.fetch_recent_plays.side_effect = transfer_owner
        with patch.object(workflow, "create_user_spotify_client", return_value=client):
            outcomes = poll_connections(open_session=self.sessions)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].failure, "poll_failed")
        self.assertEqual(self.events(), [])

    def test_tracking_job_keeps_per_connection_outcomes_and_ignores_push_and_unsupported(self):
        first = self.connect()
        with self.sessions() as session, listening_write(session):
            sources = IngestionSourceRepository(session)
            second = sources.create(1, provider="fixture", kind="connection", transport="poll",
                                    account_key="one", now_us=utc_us()).id
            third = sources.create(1, provider="fixture", kind="connection", transport="poll",
                                   account_key="two", now_us=utc_us()).id
            sources.create(1, provider="fixture", kind="connection", transport="push",
                           account_key="push", now_us=utc_us())
            sources.create(1, provider="unsupported", kind="connection", transport="poll",
                           account_key="unknown", now_us=utc_us())
        client = Mock()
        client.account_id.return_value = "spotify-fixture"
        client.fetch_recent_plays.side_effect = TimeoutError("protected provider data")
        outcome_counts = {"tracks_fetched": 0, "accepted_plays": 0, "duplicate_plays": 0, "pending_batch_count": 0}
        handlers = [Mock(), Mock()]
        for handler in handlers:
            handler.poll.return_value = PollAcquisition(outcome_counts, frozenset())
        factory = Mock(side_effect=handlers)
        with (
            patch.dict(poll_jobs.POLL_HANDLERS, {"fixture": factory}),
            patch.object(poll_jobs, "job_session_factory", return_value=nullcontext(self.sessions)) as sessions,
            patch.object(workflow, "create_user_spotify_client", return_value=client),
        ):
            outcomes = poll_jobs.run_tracking_for_all_users()
        sessions.assert_called_once_with()
        self.assertEqual([result.source_id for result in outcomes], [first, second, third])
        self.assertEqual([result.user_id for result in outcomes], [1, 1, 1])
        self.assertEqual([result.provider for result in outcomes], ["spotify", "fixture", "fixture"])
        self.assertEqual([result.failure for result in outcomes], ["poll_failed", None, None])
        self.assertEqual([result.counts for result in outcomes], [None, outcome_counts, outcome_counts])
        self.assertEqual(factory.call_count, 2)
        for handler, source_id in zip(handlers, (second, third)):
            handler.poll.assert_called_once()
            self.assertEqual(handler.poll.call_args.args[0].source_id, source_id)


    def test_lastfm_acquires_with_no_open_transaction_during_fetch(self):
        receipt = self.queue_lastfm()
        with self.sessions() as session:
            def fetch(*_args):
                self.assertFalse(session.in_transaction())
                return LastfmFetchResult([scrobble("Play")], 1)

            with patch.object(lastfm, "fetch_lastfm_recent_tracks", side_effect=fetch):
                result = entrypoints.run_import_session(session, receipt)
        self.assertEqual(result.summary.new_event_rows, 1)

    def test_scheduled_poll_rejects_replacement_profile_after_closing_provider_read(self):
        self.connect()
        client = Mock()
        client.account_id.return_value = "spotify-fixture"

        def replace_profile():
            self.assertEqual(self.engine.pool.checkedout(), 0)
            with self.engine.begin() as connection:
                connection.exec_driver_sql("DELETE FROM ingestion_sources WHERE user_id=1")
                connection.exec_driver_sql("DELETE FROM user_spotify_credentials WHERE user_id=1")
                connection.exec_driver_sql("DELETE FROM users WHERE id=1")
                connection.exec_driver_sql(
                    "INSERT INTO users (id,slug,display_name,is_active,spotify_sync_enabled,profile_uuid,owner_account_id) "
                    "VALUES (1,'profile-1','Replacement',1,1,?,1)", (str(UUID(int=42)),),
                )
            self.connect()
            return [poll_play("Stale")]

        client.fetch_recent_plays.side_effect = replace_profile
        with patch.object(workflow, "create_user_spotify_client", return_value=client):
            outcomes = poll_connections(open_session=self.sessions)
        self.assertEqual(outcomes[0].failure, "poll_failed")
        self.assertEqual(self.events(), [])


    def test_scheduled_spotify_checks_inactive_profile_before_creating_client(self):
        self.connect()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE users SET is_active=0 WHERE id=1")
        with patch.object(workflow, "create_user_spotify_client") as client:
            results = poll_connections(open_session=self.sessions)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].failure, "poll_failed")
        client.assert_not_called()
