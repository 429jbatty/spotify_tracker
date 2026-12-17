"""Behavioral telemetry contracts; all provider work is mocked."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests
from sqlalchemy import event, text
from structlog.contextvars import get_contextvars, merge_contextvars
from structlog.testing import capture_logs

from backend.app.database.engine import get_engine, session_factory_for
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.observability import operation, stage, count, provider_call, wait, observed
from backend.app.observability.database import stage_effects
from backend.app.observability.limits import bound_event, MAX_RECORD_BYTES
from backend.app.observability.operations import current_operation


@contextmanager
def events():
    with capture_logs(processors=[merge_contextvars]) as captured:
        yield captured


def finished(logs, kind=None):
    return [row for row in logs if row['event'] == 'operation_finished'
            and (kind is None or row['operation_type'] == kind)]


class OperationContractTests(unittest.TestCase):
    def test_generic_workflow_child_isolation_and_context_restoration(self):
        before = get_contextvars()
        with events() as logs:
            with operation('maintenance_example') as parent:
                count('items_processed', 3)
                with operation('independent_child') as child:
                    count('items_processed', 5)
                count('items_processed', 2)
        rows = {row['operation_type']: row for row in finished(logs)}
        self.assertEqual(rows['maintenance_example']['items_processed'], 5)
        self.assertEqual(rows['independent_child']['items_processed'], 5)
        self.assertEqual(rows['independent_child']['caused_by_operation_id'], parent.operation_id)
        self.assertNotEqual(child.operation_id, parent.operation_id)
        self.assertEqual(get_contextvars(), before)
        self.assertIsNone(current_operation())
        self.assertIsNone(rows['maintenance_example']['source_id'])

    def test_inner_failing_stage_and_original_exception_survive(self):
        failure = RuntimeError('sensitive provider text')
        with events() as logs, self.assertRaises(RuntimeError) as raised:
            with operation('maintenance_example'):
                with stage('outer', detail=True), stage('inner', detail=True):
                    raise failure
        self.assertIs(raised.exception, failure)
        terminal = finished(logs)[0]
        self.assertEqual((terminal['outcome'], terminal['failed_stage']), ('failed', 'inner'))
        self.assertNotIn('sensitive provider text', repr(logs))
        self.assertEqual(len(finished(logs)), 1)

    def test_bad_context_builder_and_logger_cannot_change_result(self):
        @observed('generic', context=lambda: 1 / 0)
        def business():
            return 'unchanged'
        with patch('backend.app.observability.operations.structlog.get_logger', side_effect=RuntimeError('offline')):
            self.assertEqual(business(), 'unchanged')
        self.assertIsNone(current_operation())

    def test_thread_attempts_have_independent_identity_and_counters(self):
        def run(value):
            with operation('generic', user_id=value) as attempt:
                count('items_processed', value)
                return attempt.operation_id, attempt.fields['user_id'], attempt.counters['items_processed']
        with events(), ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(run, (1, 2)))
        self.assertEqual([row[1:] for row in rows], [(1, 1), (2, 2)])
        self.assertNotEqual(rows[0][0], rows[1][0])

    def test_repeated_stages_and_dimensions_have_bounded_output(self):
        with events() as logs:
            with operation('generic') as attempt:
                for _ in range(10000):
                    with stage('batch'):
                        count('items_processed')
                for index in range(100):
                    attempt.summary('cache', {'cache_name': f'cache_{index}'}, lookup_count=1)
        self.assertLessEqual(len(logs), 67)
        self.assertTrue(finished(logs)[0]['detail_truncated'])
        summary = next(row for row in logs if row['event'] == 'operation_stage_summary')
        self.assertEqual(summary['count'], 10000)

    def test_record_bound_after_context_merge_preserves_valid_identity(self):
        record = {'event': 'operation_finished', 'operation_id': 'fixed', 'operation_type': 'generic',
                  'outcome': 'succeeded', **{f'field_{i}': 'x' * 150 for i in range(200)}}
        bounded = bound_event(None, None, record)
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=True).encode()), MAX_RECORD_BYTES)
        self.assertEqual(bounded['operation_id'], 'fixed')
        self.assertTrue(bounded['detail_truncated'])

    def test_opt_out_preserves_business_work_and_compatibility_logging(self):
        import structlog
        with events() as logs, patch.dict(os.environ, {'ALBUMARY_OPERATION_LOGGING_ENABLED': 'false'}):
            with operation('generic'), stage('work', detail=True):
                count('items_processed', 5)
                structlog.get_logger().info('compatibility_event')
        self.assertEqual([row['event'] for row in logs], ['compatibility_event'])

    def test_opaque_sdk_wait_does_not_invent_http_visibility(self):
        with events() as logs, operation('generic'):
            with provider_call('sdk', 'read'):
                with wait('sdk', 'read', 'retry'):
                    pass
        summaries = [row for row in logs if row['event'] == 'operation_provider_summary']
        self.assertEqual(len(summaries), 1)
        self.assertFalse(summaries[0]['attempts_observable'])
        self.assertEqual(summaries[0]['call_count'], 1)


class DatabaseMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.engine = get_engine('sqlite:///:memory:')
        self.addCleanup(self.engine.dispose)
        self.sessions = session_factory_for(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql('CREATE TABLE sample (id INTEGER PRIMARY KEY)')

    def test_rollback_discards_effects_and_next_commit_is_independent(self):
        with events() as logs:
            with operation('generic'):
                with self.sessions() as session:
                    with self.assertRaises(ValueError):
                        with listening_write(session):
                            session.execute(text('INSERT INTO sample VALUES (1)'))
                            stage_effects(session, committed_batch_count=1, committed_accepted_rows=1)
                            raise ValueError('rollback')
                    with listening_write(session):
                        session.execute(text('INSERT INTO sample VALUES (2)'))
                        stage_effects(session, committed_batch_count=1, committed_accepted_rows=1)
        terminal = finished(logs)[0]
        self.assertEqual(terminal['committed_accepted_rows'], 1)
        self.assertEqual(terminal['committed_batch_count'], 1)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('SELECT id FROM sample').all(), [(2,)])

    def test_after_commit_failure_marks_unknown_without_erasing_prior_commit(self):
        with events() as logs:
            with operation('generic'):
                with self.sessions() as session:
                    def after_commit(_session):
                        raise RuntimeError('callback failed')
                    event.listen(session, 'after_commit', after_commit)
                    with self.assertRaises(RuntimeError):
                        with listening_write(session):
                            session.execute(text('INSERT INTO sample VALUES (1)'))
                            stage_effects(session, committed_batch_count=1, committed_accepted_rows=1)
        terminal = finished(logs)[0]
        self.assertEqual(terminal['checkpoint_commit_state'], 'unknown')
        self.assertIsNone(terminal['checkpoint_committed'])
        self.assertNotIn('committed_accepted_rows', terminal)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql('SELECT id FROM sample').scalar(), 1)

    def test_sqlite_lock_timeout_is_measured_separately_from_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = get_engine(f'sqlite:///{Path(directory) / "locked.sqlite"}')
            try:
                @event.listens_for(engine, 'connect')
                def short_timeout(connection, _record):
                    connection.execute('PRAGMA busy_timeout=10')
                sessions = session_factory_for(engine)
                with engine.connect() as lock:
                    lock.exec_driver_sql('BEGIN IMMEDIATE')
                    with events() as logs, self.assertRaises(Exception):
                        with operation('generic'), sessions() as session, listening_write(session):
                            self.fail('contended writer should not enter body')
                    lock.rollback()
                terminal = finished(logs)[0]
                self.assertEqual(terminal['outcome'], 'failed')
                self.assertGreater(terminal['db_lock_acquisition_ms'], 0)
                self.assertGreaterEqual(terminal['db_checkout_ms'], 0)
                self.assertNotIn('committed_batch_count', terminal)
            finally:
                engine.dispose()

    def test_failed_cursor_does_not_leak_timing_into_reused_connection(self):
        with events() as logs:
            with operation('first'):
                with self.sessions() as session, self.assertRaises(Exception):
                    session.execute(text('SELECT * FROM nonexistent_secret_table'))
            with operation('second'):
                with self.sessions() as session:
                    session.execute(text('SELECT 1'))
        self.assertEqual([row['db_statement_count'] for row in finished(logs)], [1, 1])
        failed = [row for row in logs if row['event'] == 'operation_database_summary' and row['operation_type'] == 'first']
        self.assertEqual(failed[0]['failed_statement_count'], 1)
        self.assertNotIn('nonexistent_secret_table', repr(logs))

    def test_resolution_outcome_uses_applied_pending_decisions_not_stale_plans(self):
        from backend.app.services.listening import resolution, completion
        plans = [SimpleNamespace(status='resolved'), SimpleNamespace(status='pending')]
        def apply(session, _plans, **kwargs):
            stage_effects(session, resolution_applied_plans=1, resolution_pending_events=1)
            return resolution.ResolutionBatch(2, 1, frozenset())
        with events() as logs, self.sessions() as session, \
             patch.object(resolution, 'prepare_resolution_batch', return_value=plans), \
             patch.object(resolution, 'apply_resolution_batch', side_effect=apply), \
             patch.object(completion, 'rebuild_affected'):
            resolution.resolve_due_events(session)
        self.assertEqual(finished(logs)[0]['outcome'], 'deferred')

    def test_no_log_io_while_write_lock_is_held(self):
        emitted_while_locked = []
        from backend.app.observability import operations
        original = operations.structlog.get_logger
        with self.sessions() as session:
            def logger(*args):
                emitted_while_locked.append(bool(session.info.get('listening_write')))
                return original(*args)
            with events(), patch.object(operations.structlog, 'get_logger', side_effect=logger), operation('generic'):
                with listening_write(session), stage('write_inner', detail=True):
                    session.execute(text('INSERT INTO sample VALUES (1)'))
                    stage_effects(session, committed_batch_count=1)
        self.assertFalse(any(emitted_while_locked))


class ProviderMeasurementTests(unittest.TestCase):
    def test_musicbrainz_http_failures_group_by_status_without_changing_attempts(self):
        from backend.app.clients import musicbrainz as mb
        responses = [Mock(status_code=status, headers={}, content=b'secret body')
                     for status in (200, 404, 503, 503, 429, 400)]
        responses[0].json.return_value = {}
        with events() as logs, operation('generic'), patch.object(mb, '_rate_limited_request'), \
             patch('requests.get', side_effect=responses):
            self.assertEqual(mb._listening_request('recording', fmt='json'), {})
            self.assertIsNone(mb._listening_request('recording'))
            for expected in (mb.TemporaryThrottle, mb.TemporaryThrottle, mb.ProviderOutage, mb.MetadataUnavailable):
                with self.assertRaises(expected) as raised:
                    mb._listening_request('recording', query='secret query')
                self.assertIs(type(raised.exception), expected)
        failures = [row for row in logs if row['event'] == 'operation_provider_failure_summary']
        self.assertCountEqual([(row['status_code'], row['failure_count']) for row in failures],
                              [(503, 2), (429, 1), (400, 1)])
        for row in failures:
            self.assertEqual((row['remote_provider'], row['remote_operation'], row['failure_kind']),
                             ('musicbrainz', 'find_recordings', 'http'))
        summary, = [row for row in logs if row['event'] == 'operation_provider_summary']
        self.assertEqual((summary['observed_attempt_count'], summary['failed_attempt_count'],
                          summary['rate_limited_count'], summary['timeout_count']), (6, 4, 1, 0))
        self.assertNotIn('secret', repr(logs))

    def test_musicbrainz_transport_failures_omit_exception_details(self):
        from backend.app.clients import musicbrainz as mb
        cases = [(requests.exceptions.ConnectTimeout, 'timeout'), (requests.exceptions.SSLError, 'tls'),
                 (requests.exceptions.ProxyError, 'proxy'), (requests.ConnectionError, 'connection'),
                 (requests.RequestException, 'transport')]
        for error, kind in cases:
            with self.subTest(kind=kind), events() as logs, operation('generic'), \
                 patch.object(mb, '_rate_limited_request'), patch('requests.get', side_effect=error('secret')), \
                 self.assertRaises(mb.ProviderOutage):
                mb._listening_request('release', mbid='secret')
            failure, = [row for row in logs if row['event'] == 'operation_provider_failure_summary']
            self.assertEqual((failure['remote_operation'], failure['failure_kind'], failure['failure_count']),
                             ('album_release', kind, 1))
            self.assertIsNone(failure.get('status_code'))
            summary, = [row for row in logs if row['event'] == 'operation_provider_summary']
            self.assertEqual((summary['observed_attempt_count'], summary['failed_attempt_count'],
                              summary['timeout_count']), (1, 1, int(kind == 'timeout')))
            self.assertNotIn('secret', repr(logs))

    def test_malformed_json_and_timeout_count_one_actual_attempt(self):
        from backend.app.clients import musicbrainz as mb, listenbrainz as lb
        for provider in ('musicbrainz', 'listenbrainz'):
            for failure in ('json', 'timeout'):
                response = Mock(status_code=200, headers={})
                response.json.side_effect = requests.exceptions.JSONDecodeError('bad', 'bad', 0)
                request = 'requests.get' if provider == 'musicbrainz' else 'requests.post'
                kwargs = {'side_effect': requests.Timeout('secret')} if failure == 'timeout' else {'return_value': response}
                with self.subTest(provider=provider, failure=failure), events() as logs, operation('generic'), \
                     patch(request, **kwargs), patch.object(mb, '_rate_limited_request'), patch.object(lb, 'request_slot', return_value=nullcontext(Mock())), \
                     patch.dict(os.environ, {'ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN': 'secret'}), self.assertRaises(mb.MetadataUnavailable):
                    if provider == 'musicbrainz':
                        mb._listening_request('recording', fmt='json')
                    else:
                        lb.lookup_recordings([lb.RecordingQuery('artist', 'title', None)])
                rows = [row for row in logs if row['event'] == 'operation_provider_summary']
                self.assertEqual(sum(row.get('observed_attempt_count', 0) for row in rows), 1)
                self.assertEqual(sum(row.get('call_count', 0) for row in rows), 1)
                self.assertNotIn('secret', repr(logs))

    def test_listenbrainz_no_token_is_no_remote_call(self):
        from backend.app.clients import listenbrainz as lb
        with events() as logs, operation('generic'), patch.dict(os.environ, {}, clear=True), patch('requests.post') as post:
            self.assertEqual(lb.lookup_recordings([lb.RecordingQuery('artist', 'title', None)]), {})
        post.assert_not_called()
        self.assertNotIn('provider_call_count', finished(logs)[0])
