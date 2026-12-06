"""Run real captured reports through the application on disposable migrated SQLite."""

from copy import deepcopy
from unittest.mock import patch
from unittest.mock import Mock


from backend.app.database.models import listening as models
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.services.imports import entrypoints as imports
from backend.app.services.imports import spotify as spotify_import
from backend.app.services.listening import resolution
from backend.app.services.listening.plays import utc_us
from backend.app.services.tracking import entrypoints as tracking
from backend.app.services.tracking import spotify
from backend.app.clients.spotify_user import SpotifyUserClient
from tests.test_listening_ingestion import ListeningIngestionFixture

from .changes import row_changes, snapshot_tables

TABLES = (
    models.SongEvent, models.SubmittedMetadata, models.ListeningAlbum,
    models.IngestionSource, models.RecordingAutoMapping, models.AlbumLookupCache,
    models.AlbumAttempt, models.AttemptEvent, models.ListeningUserAlbum,
    models.ListeningAlbumListen, models.RecordingManualMapping, models.ListeningImportLog,
)


class ReviewHarness(ListeningIngestionFixture):
    """Reuse only database/profile setup; leave actual matching and clients intact."""

    mock_resolution = False


class Example:
    """One isolated execution with real inputs and captured database boundaries."""

    def __init__(self, identifier, title, question, tape):
        self.data = {'id': identifier, 'title': title, 'question': question, 'steps': [], 'inputs': []}
        self.fixture = ReviewHarness()
        self.tape = tape
        self.acquisition_traces = []

    def __enter__(self):
        f = self.fixture
        f.setUp()
        # Remove the integration harness's unrelated bootstrap album and sources.
        # Sandbox accounts remain setup only, never claimed as captured user data.
        with f.engine.begin() as connection:
            connection.exec_driver_sql('DELETE FROM ingestion_sources')
            connection.exec_driver_sql('DELETE FROM albums')
        f.now = utc_us()
        patch.object(resolution, 'utc_us', side_effect=lambda: f.now).start()
        # Observe the actual injected staging contract without replacing its behavior.
        # Use the same transaction: a second session would miss uncommitted rows.
        for module in (spotify_import, spotify):
            original = module.stage_acquisition

            def observe(session, *args, _original=original, **kwargs):
                before = snapshot_tables(session, TABLES)
                result = _original(session, *args, **kwargs)
                after = snapshot_tables(session, TABLES)
                self.acquisition_traces.append((before, after))
                return result

            observer = patch.object(module, 'stage_acquisition', side_effect=observe)
            observer.start()
            f.addCleanup(observer.stop)
        self.start_request = len(self.tape.used)
        return self

    def __exit__(self, *_):
        self.fixture.doCleanups()
        self.tape.replay_outage = False

    def reports(self, records):
        """Select unchanged captured values with documented privacy omissions.

        Args:
            records: Captured native Spotify rows and their original-file provenance.
        """
        for record in records:
            self.data['inputs'].append({'provider': 'Spotify', 'transport': 'Real ZIP report',
                                        'payload': record['payload'], 'provenance': record['provenance']})
        return [record['payload'] for record in records]

    def acquire(self, rows):
        """Import a new temporary ZIP containing selected real reports.

        Args:
            rows: Real native rows; their original dates, titles and IDs are retained.
        """
        f = self.fixture
        receipt, _ = f.queue_zip(list(rows))
        # Pause only automatic dispatch to photograph the committed raw boundary.
        # The same prepare/apply implementation is invoked explicitly immediately after.
        with patch.object(imports, 'run_due_resolution'):
            f.assertEqual(f.run_import(receipt.import_session_id).status, 'completed')

    def acquire_live(self, record):
        """Poll with an actual captured native item through the real Spotify client.

        Args:
            record: Captured account ID and selected native recent-play response.
        """
        native = record['payload']
        self.data['inputs'].append({'provider': 'Spotify', 'transport': 'Captured live poll',
                                    'payload': native, 'provenance': record['provenance']})
        self.capture('Real native Spotify report', 'This item and account identity were captured from the actual Spotify API. It is not reconstructed from a ZIP report.', stage='source')
        f = self.fixture
        # Inert sandbox credentials avoid storing any real OAuth token in review
        # databases. Only provider transport is replaced with the captured values.
        f.connect(account=record['account_id'], token='inert-review-credential')
        sdk = Mock()
        sdk.current_user.return_value = {'id': record['account_id']}
        sdk.current_user_recently_played.return_value = {'items': [native]}
        client = SpotifyUserClient(sdk)
        with patch.object(spotify, 'create_user_spotify_client', return_value=client), patch.object(tracking, 'run_due_resolution'):
            tracking.poll_connections(open_session=f.sessions)
        self.capture('Connection play saved', 'The actual Spotify workflow parsed the native report, checked the captured account identity and committed the play and checkpoint.', stage='acquired')
        self.match()

    def capture(self, title, description, *, stage, plans=(), result=None):
        """Record actual database rows and actual prepared Python decisions.

        Args:
            title: Navigation label.
            description: Explanation of the executed boundary.
            stage: Source, acquired, prepared or saved pipeline boundary.
            plans: Actual EventResolution objects from the prepare operation.
            result: Actual committed ResolutionBatch, if present.
        """
        with self.fixture.sessions() as session:
            tables = snapshot_tables(session, TABLES)
        previous = self.data['steps'][-1]['tables'] if self.data['steps'] else tables
        operations = []
        cursor = previous
        for before, after in self.acquisition_traces:
            operations.append({'label': 'Import / connection setup before staging',
                               'changes': row_changes(cursor, before, TABLES)})
            operations.append({'label': 'stage_acquisition(...)',
                               'changes': row_changes(before, after, TABLES)})
            cursor = after
        if self.acquisition_traces:
            operations.append({'label': 'Import / connection finalization after staging',
                               'changes': row_changes(cursor, tables, TABLES)})
        else:
            operations.append({'label': title, 'changes': row_changes(previous, tables, TABLES)})
        self.acquisition_traces.clear()
        step = {'title': title, 'description': description, 'stage': stage, 'tables': tables,
                'operations': operations,
                'inputs': self.data['inputs'], 'requests': self.tape.used[self.start_request:],
                'plans': [{'event_id': plan.event.event_id, 'status': plan.status,
                           'explanation': plan.explanation, 'next_check_us': plan.next_check_us,
                           'reference': {'release_mbid': plan.selection.reference.release_mbid,
                                         'tracklist': plan.selection.reference.tracklist}
                           if plan.selection and plan.selection.reference else None} for plan in plans],
                'result': {'selected': result.selected, 'applied': result.applied,
                           'affected': sorted(result.affected)} if result else None}
        self.data['steps'].append(deepcopy(step))

    def match(self):
        """Execute the real prepare/apply pair, asserting raw-report preservation."""
        f = self.fixture
        with f.sessions() as session:
            plans = resolution.prepare_resolution_batch(session, now_us=f.now, user_id=1)
            self.capture('Matching prepared', 'The actual Python code prepared these decisions. Stored rows are still pending.',
                         stage='prepared', plans=plans)
            with listening_write(session):
                result = resolution.apply_resolution_batch(session, plans, now_us=f.now)
        f.assertEqual(result.applied, len(plans))
        self.capture('Matching saved', 'The writer rechecked its inputs and committed these actual results. Phase 5 has not run.',
                     stage='saved', result=result)
        before = next(step['tables']['song_events'] for step in reversed(self.data['steps']) if step['stage'] == 'acquired')
        f.assertEqual([r['original_report_json'] for r in before],
                      [r['original_report_json'] for r in self.data['steps'][-1]['tables']['song_events']])
        f.assertEqual(self.data['steps'][-1]['tables']['album_listens'], [])

    def retry(self):
        """Run the actual global due-work scheduler with no Spotify connection."""
        return tracking.poll_connections(open_session=self.fixture.sessions)


def stored_event(example, index=0):
    """Read an actual retained event from the latest snapshot.

    Args:
        example: Example whose stored rows are being asserted.
        index: Zero-based event index.
    """
    return example.data['steps'][-1]['tables']['song_events'][index]
