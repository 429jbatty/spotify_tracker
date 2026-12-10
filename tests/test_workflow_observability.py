"""Committed workflow effects and resumptions through real SQLite boundaries."""
from contextlib import ExitStack
from unittest.mock import Mock, patch
from structlog.contextvars import bound_contextvars
from backend.app.services.tracking.models import ScheduledPollTarget

from backend.app.clients import musicbrainz as mb
from backend.app.clients.spotify_catalog import SpotifyCatalogUnavailable
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.imports import spotify as zip_workflow, lastfm
from backend.app.services.listening import resolution
from backend.app.services.metadata import entrypoints as metadata
from backend.app.services.tracking import spotify, entrypoints as tracking
from backend.app.clients.lastfm import LastfmFetchResult
from tests.test_listening_ingestion import ListeningIngestionFixture, poll_play, scrobble, zip_play
from tests.test_operation_observability import events, finished


class WorkflowObservabilityTests(ListeningIngestionFixture):
    def test_initial_sync_read_failure_keeps_manual_and_scheduled_target_profile(self):
        for target in (self.profile, ScheduledPollTarget(2, 99, 'spotify', 'poll', 'fixture', 1)):
            expected_profile = target.profile_id if target is self.profile else target.user_id
            with self.subTest(profile=expected_profile), events() as logs, \
                 bound_contextvars(user_id=999), \
                 patch.object(spotify, '_load_snapshot', side_effect=RuntimeError('secret')), \
                 self.assertRaises(spotify.TrackingFailed):
                worker = spotify.spotify_poll(self.sessions)
                worker.sync_owned(target) if target is self.profile else worker.poll(target)
            terminal = finished(logs, 'acquisition')[0]
            self.assertEqual(terminal['user_id'], expected_profile)
            self.assertEqual(terminal['failed_stage'], 'read_snapshot')
            self.assertEqual(terminal['outcome'], 'failed')
            self.assertFalse(terminal['checkpoint_committed'])
            self.assertNotIn('secret', repr(logs))
            failures = [row for row in logs if row['event'] == 'spotify_sync_failed']
            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0]['user_id'], expected_profile)
            self.assertEqual(failures[0]['sync_phase'], 'read_snapshot')
            started = next(row for row in logs if row['event'] == 'operation_started')
            self.assertEqual(started['user_id'], expected_profile)

    def test_sync_summaries_keep_final_profile_after_inner_context_restores(self):
        self.connect()
        provider = Mock()
        provider.account_id.return_value = 'spotify-fixture'
        provider.fetch_recent_plays.return_value = [poll_play('Song')]
        with events() as logs, patch.object(spotify, 'create_user_spotify_client', return_value=provider):
            spotify.sync_owned_spotify(self.profile, open_session=self.sessions)
        terminal = finished(logs, 'acquisition')[0]
        summaries = [row for row in logs if row['event'].endswith('_summary')
                     and row['operation_id'] == terminal['operation_id']]
        self.assertTrue(summaries)
        for row in summaries:
            self.assertEqual(row['user_id'], self.profile.profile_id)
            self.assertEqual(row['source_id'], terminal['source_id'])

    def test_completed_import_no_work_keeps_known_profile_and_source(self):
        receipt, _ = self.queue_zip([zip_play('Song')])
        self.run_import(receipt.import_session_id)
        with events() as logs:
            self.run_import(receipt.import_session_id)
        terminal = finished(logs, 'acquisition')[0]
        self.assertEqual(terminal['outcome'], 'no_work')
        self.assertEqual(terminal['user_id'], self.profile.profile_id)
        self.assertEqual(terminal['source_id'], receipt.import_session_id)

    def test_sync_failure_after_commit_keeps_effects_and_failing_stage(self):
        self.connect()
        provider = Mock()
        provider.account_id.return_value = 'spotify-fixture'
        provider.fetch_recent_plays.return_value = [poll_play('Song')]
        with events() as logs, patch.object(spotify, 'create_user_spotify_client', return_value=provider), \
             patch.object(SongEventRepository, 'due', side_effect=RuntimeError('secret')), self.assertRaises(spotify.TrackingFailed):
            spotify.sync_owned_spotify(self.profile, open_session=self.sessions)
        terminal = finished(logs, 'acquisition')[0]
        self.assertEqual((terminal['outcome'], terminal['failed_stage']), ('failed', 'read_pending'))
        self.assertTrue(terminal['checkpoint_committed'])
        self.assertEqual(terminal['committed_accepted_rows'], 1)
        self.assertEqual(len(self.events()), 1)
        self.assertNotIn('secret', repr(logs))

    def test_partial_zip_failure_then_resume_reports_only_attempt_deltas(self):
        receipt, artifact = self.queue_zip([zip_play('First'), zip_play('Second', spotify_track_uri='spotify:track:other')])
        original = zip_workflow.SpotifyZipImport._store_batch
        calls = 0
        def store(worker, *args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise SpotifyCatalogUnavailable('secret transport detail')
            return original(worker, *args)
        with events() as logs, patch.object(zip_workflow, 'ZIP_BATCH_ROWS', 1), \
             patch.object(zip_workflow.SpotifyZipImport, '_store_batch', store):
            with self.assertRaises(SpotifyCatalogUnavailable):
                self.run_import(receipt.import_session_id)
        first = finished(logs, 'acquisition')[0]
        self.assertEqual(first['outcome'], 'deferred')
        self.assertEqual((first['committed_accepted_rows'], first['committed_batch_count']), (1, 1))
        self.assertTrue(artifact.exists())
        with events() as resumed:
            self.assertEqual(self.run_import(receipt.import_session_id).status, 'completed')
        second = finished(resumed, 'acquisition')[0]
        self.assertNotEqual(first['operation_id'], second['operation_id'])
        self.assertEqual(first['import_session_id'], second['import_session_id'])
        self.assertEqual(second['committed_accepted_rows'], 1)
        self.assertEqual(second['receipt_total_accepted_rows'], 2)
        self.assertEqual(len(self.events()), 2)
        self.assertFalse(artifact.exists())

    def test_lastfm_failure_commits_status_but_no_acquisition_batch(self):
        receipt = self.queue_lastfm()
        with events() as logs, patch.object(lastfm, 'fetch_lastfm_recent_tracks', side_effect=ValueError('offline')):
            with self.assertRaises(ValueError):
                self.run_import(receipt)
        terminal = finished(logs, 'acquisition')[0]
        self.assertEqual(terminal['failed_stage'], 'fetch_source')
        self.assertNotIn('committed_batch_count', terminal)
        self.assertFalse(terminal['checkpoint_committed'])
        self.assertEqual(self.events(), [])

    def test_scheduler_resolves_retained_work_without_any_connection(self):
        receipt = self.queue_lastfm()
        with patch.object(lastfm, 'fetch_lastfm_recent_tracks', return_value=LastfmFetchResult([
            scrobble('Song', album={'#text': 'Uncached album', 'mbid': ''}),
        ], 1)):
            self.run_import(receipt)
        with ExitStack() as mocks:
            mocks.enter_context(patch.object(tracking, 'run_due_resolution', wraps=resolution.run_due_resolution))
            mocks.enter_context(patch.object(resolution, 'upstream_recordings', return_value={}))
            mocks.enter_context(patch.object(mb, 'find_album_groups', side_effect=mb.MetadataUnavailable('offline')))
            mocks.enter_context(patch.object(mb, 'find_recordings', return_value=mb.Page((), True)))
            mocks.enter_context(patch('requests.get', side_effect=AssertionError('unexpected live I/O')))
            with events() as logs:
                self.assertEqual(tracking.poll_connections(open_session=self.sessions), [])
        terminal = finished(logs, 'metadata_resolution')[0]
        self.assertEqual(terminal['scope'], 'multi_profile')
        self.assertIsNone(terminal['source_id'])
        self.assertEqual(terminal['resolution_due_events'], 1)
        self.assertEqual(terminal['resolution_applied_plans'], 1)
        self.assertEqual(terminal['resolution_pending_events'], 1)
        self.assertEqual(terminal['outcome'], 'deferred')
        reasons = [row for row in logs if row['event'] == 'operation_resolution_summary']
        self.assertEqual(sum(row['event_count'] for row in reasons), 1)
        self.assertEqual(reasons[0]['reason'], 'provider_unavailable')

    def test_manual_refresh_initial_selection_failure_has_independent_attempt(self):
        with events() as logs, self.assertRaises(KeyError):
            metadata.refresh_owned_album(self.profile, self.sessions, 99999)
        terminal = finished(logs, 'metadata_refresh')[0]
        self.assertEqual((terminal['album_id'], terminal['outcome'], terminal['failed_stage']), (99999, 'failed', 'read_target'))
        self.assertIsNone(terminal['source_id'])
        self.assertIsNone(terminal['import_session_id'])
