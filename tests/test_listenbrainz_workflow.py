"""Verify ListenBrainz acquisition, source races and owner-only API on SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from structlog.testing import capture_logs

from backend.app.authorization import ProfileAuthorityChanged
from backend.app.clients import listenbrainz
from backend.app.database.models import product_events
from backend.app.database.models.listening import IngestionSource
from backend.app.database.repositories.account_repository import AccountRepository
from backend.app.database.repositories.ingestion_source_repository import SourceConflict
from backend.app.main import create_app
from backend.app.services.auth.sessions import stage_session
from backend.app.services.listening.plays import SECOND_US, iso_time
from backend.app.services.listening.resolution import ResolutionBatch
from backend.app.services.tracking import entrypoints as scheduler, listenbrainz as polling
from backend.app.services.tracking import listenbrainz_connection as connection
from tests.listenbrainz_fixture import START, history_page, history_play, mbid
from tests.test_listening_ingestion import Interrupted, ListeningIngestionFixture


class ListenBrainzWorkflowFixture(ListeningIngestionFixture):
    def setUp(self):
        super().setUp()
        self.now_us = START * SECOND_US
        self.rows = []
        self.proof = patch.object(listenbrainz, "validate_token", return_value="fixture").start()
        self.history = patch.object(listenbrainz, "fetch_history", side_effect=self._history_page).start()
        for module in (connection, polling):
            patch.object(module, "utc_us", side_effect=lambda: self.now_us).start()
        if self.mock_resolution:
            patch.object(polling, "run_due_resolution", return_value=ResolutionBatch(0, 0, frozenset())).start()

    def _history_page(self, _username, *, min_ts, deadline):
        return history_page(self.rows, min_ts)

    def link(self):
        return connection.connect_owned(self.profile, token=SecretStr("private-proof"), open_session=self.sessions)

    def status(self):
        with self.sessions() as session:
            return connection.status_owned(session, self.profile)

    def sync(self):
        return polling.listenbrainz_poll(self.sessions).sync_owned(self.profile)

    def unlink(self):
        connection.disconnect_owned(self.profile, open_session=self.sessions)

    def sources(self):
        with self.sessions() as session:
            return list(session.scalars(select(IngestionSource).where(
                IngestionSource.provider == "listenbrainz",
            ).order_by(IngestionSource.id)))


class ListenBrainzLifecycleTests(ListenBrainzWorkflowFixture):
    def test_activation_rounds_up_and_active_reverification_preserves_coverage(self):
        self.now_us += SECOND_US // 2
        self.assertEqual(self.link().active_from, iso_time((START + 1) * SECOND_US))
        self.rows = [history_play(START, "Before"), history_play(START + 1, "At boundary")]
        self.now_us = (START + 2) * SECOND_US
        self.assertEqual(self.sync().accepted_plays, 1)
        original = self.sources()[0]
        self.now_us += 10 * SECOND_US
        self.assertEqual(self.link().covered_through, iso_time((START + 2) * SECOND_US))
        current = self.sources()[0]
        self.assertEqual((current.id, current.incarnation), (original.id, original.incarnation))
        self.assertEqual(current.generation, original.generation + 1)
        self.assertEqual(current.checkpoint_json, original.checkpoint_json)
        self.rows.append(history_play(START + 5, "During ordinary downtime"))
        self.assertEqual(self.sync().accepted_plays, 1)
        self.assertEqual([row.listened_at_us // SECOND_US for row in self.events()], [START + 1, START + 5])

        with self.sessions() as session:
            self.assertEqual(session.scalars(select(product_events.c.event_name).order_by(product_events.c.id)).all(),
                             ["tracking_connected", "tracking_working"])

    def test_reconnect_and_switch_back_each_exclude_the_disconnected_period(self):
        self.link()
        self.rows = [history_play(START, "First activation")]
        self.sync()
        first_id = self.sources()[0].id
        self.unlink()
        self.assertFalse(self.status().connected)
        self.now_us = (START + 10) * SECOND_US + 1
        self.assertEqual(self.link().active_from, iso_time((START + 11) * SECOND_US))
        self.assertIsNone(self.status().newest_accepted_at)
        self.rows.extend([history_play(START + 10, "During disconnect"), history_play(START + 11, "Reactivated")])
        self.now_us += 2 * SECOND_US
        self.assertEqual(self.sync().accepted_plays, 1)
        self.proof.return_value = "new-account"
        self.assertEqual(self.link().username, "new-account")
        self.proof.return_value = "fixture"
        self.now_us = (START + 20) * SECOND_US
        self.assertEqual(self.link().active_from, iso_time((START + 20) * SECOND_US))
        self.rows.extend([history_play(START + 19, "Switched away"), history_play(START + 20, "Switched back")])
        self.assertEqual(self.sync().accepted_plays, 1)
        self.assertEqual([row.listened_at_us // SECOND_US for row in self.events()], [START, START + 11, START + 20])
        sources = self.sources()
        self.assertEqual([source.connection_state for source in sources], ["connected", "disconnected"])
        self.assertEqual([row.ingestion_source_id for row in self.events()], [first_id] * 3)

    def test_empty_disconnect_does_not_fence_first_connect_but_established_one_does(self):
        def verify_then_disconnect(_proof):
            self.unlink()
            return "fixture"

        self.proof.side_effect = verify_then_disconnect
        self.assertTrue(self.link().connected)
        with self.assertRaises(SourceConflict):
            self.link()
        self.assertFalse(self.status().connected)
        self.assertEqual(len(self.sources()), 1)

    def test_two_concurrent_proofs_commit_only_one_account(self):
        barrier = Barrier(2)
        self.proof.side_effect = lambda token: (barrier.wait(timeout=5), f"user-{token}")[1]

        def connect(index):
            try:
                return connection.connect_owned(
                    self.profile, token=SecretStr(str(index)), open_session=self.sessions,
                ).username
            except SourceConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(connect, (1, 2)))
        self.assertEqual(results.count(None), 1)
        self.assertEqual([row.account_key for row in self.sources()], [self.status().username])

    def test_validation_and_fetch_release_transactions_and_recheck_owner(self):
        active_sessions = []

        @contextmanager
        def sessions():
            with self.sessions() as session:
                active_sessions.append(session)
                try:
                    yield session
                finally:
                    active_sessions.remove(session)

        def verify(_proof):
            self.assertEqual(active_sessions, [])
            return "fixture"

        self.proof.side_effect = verify
        connection.connect_owned(self.profile, token=SecretStr("private-proof"), open_session=sessions)

        def transfer(*_args, **_kwargs):
            self.assertEqual(active_sessions, [])
            with self.engine.begin() as database:
                database.exec_driver_sql("UPDATE users SET owner_account_id=NULL WHERE id=1")
            return [history_play(START)]

        self.history.side_effect = transfer
        with self.assertRaises(ProfileAuthorityChanged):
            polling.listenbrainz_poll(sessions).sync_owned(self.profile)
        self.assertEqual(self.events(), [])
        self.assertIsNone(self.sources()[0].checkpoint_json["last_attempt_us"])

    def test_inactive_profile_cannot_fetch_history(self):
        self.link()
        checkpoint = self.sources()[0].checkpoint_json
        with self.engine.begin() as database:
            database.exec_driver_sql("UPDATE users SET is_active=0 WHERE id=1")

        with self.assertRaisesRegex(SourceConflict, "inactive profile"):
            self.sync()
        outcomes = scheduler.poll_connections(open_session=self.sessions)
        self.assertEqual([(row.provider, row.failure) for row in outcomes], [("listenbrainz", "poll_failed")])
        self.history.assert_not_called()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.sources()[0].checkpoint_json, checkpoint)

    def test_deactivation_during_fetch_preserves_events_and_checkpoint(self):
        self.link()
        checkpoint = self.sources()[0].checkpoint_json

        def deactivate(*_args, **_kwargs):
            with self.engine.begin() as database:
                database.exec_driver_sql("UPDATE users SET is_active=0 WHERE id=1")
            return [history_play(START)]

        self.history.side_effect = deactivate
        with self.assertRaisesRegex(SourceConflict, "inactive profile"):
            self.sync()
        self.assertEqual(self.events(), [])
        self.assertEqual(self.sources()[0].checkpoint_json, checkpoint)

    def test_owner_change_during_initial_validation_stores_no_connection(self):
        def transfer(_proof):
            with self.engine.begin() as session:
                session.exec_driver_sql("UPDATE users SET owner_account_id=NULL WHERE id=1")
            return "fixture"

        self.proof.side_effect = transfer
        with self.assertRaises(ProfileAuthorityChanged):
            self.link()
        self.assertEqual(self.sources(), [])

    def test_scheduled_fetch_rejects_disconnect_before_success_or_failure_status(self):
        self.link()

        def disconnect_then_fail(*_args, **_kwargs):
            self.unlink()
            raise listenbrainz.ListenBrainzError("provider_unavailable")

        self.history.side_effect = disconnect_then_fail
        outcomes = scheduler.poll_connections(open_session=self.sessions)
        self.assertEqual([(row.provider, row.failure) for row in outcomes], [("listenbrainz", "poll_failed")])
        self.assertIsNone(self.sources()[0].checkpoint_json["last_error"])
        self.assertEqual(self.events(), [])

    def test_queued_target_cannot_poll_after_active_reverification(self):
        self.link()
        source = self.sources()[0]
        target = scheduler.ScheduledPollTarget(source.user_id, source.id, source.provider, source.transport,
                                               source.incarnation, source.generation)
        self.link()
        with self.assertRaises(SourceConflict):
            polling.listenbrainz_poll(self.sessions).poll(target)
        self.history.assert_not_called()


class ListenBrainzAcquisitionTests(ListenBrainzWorkflowFixture):
    def test_split_tie_is_replayed_complete_and_fixed_upper_is_clipped(self):
        self.link()
        self.now_us = (START + 3) * SECOND_US
        self.rows = [
            history_play(START, "First"), history_play(START + 1, "Second"),
            history_play(START + 2, "Tied A"), history_play(START + 2, "Tied B"), history_play(START + 2, "Tied C"),
            history_play(START + 3, "At upper"), history_play(START + 5, "Beyond upper"),
        ]
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 4):
            self.assertEqual(self.sync().accepted_plays, 6)
        self.assertEqual([call.kwargs["min_ts"] for call in self.history.call_args_list], [START - 1, START + 1, START + 2])
        self.assertEqual([row.listened_at_us // SECOND_US for row in self.events()],
                         [START, START + 1, START + 2, START + 2, START + 2, START + 3])
        self.assertEqual(self.status().covered_through, iso_time(self.now_us))

    def test_full_single_second_keeps_last_proved_cursor_until_tie_can_be_read(self):
        self.link()
        self.now_us = (START + 8) * SECOND_US
        self.rows = [
            history_play(START, "Proved"),
            *(history_play(START + 2, f"Tied {index}") for index in range(3)),
            history_play(START + 8, "Cannot skip to here"),
        ]
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 3):
            first = self.sync()
            self.assertEqual(first.accepted_plays, 1)
            self.assertTrue(first.catch_up_remaining)
            self.assertEqual(first.last_error, "incomplete_history")
            self.assertEqual(self.status().covered_through, iso_time((START + 1) * SECOND_US))
            self.assertEqual(self.sync().accepted_plays, 0)
            self.rows.pop(1)
            self.assertEqual(self.sync().accepted_plays, 3)
        self.assertEqual(len(self.events()), 4)
        self.assertFalse(self.status().catch_up_remaining)

    def test_rotating_overlap_crosses_filtered_rows_without_starving_forward(self):
        self.link()
        self.rows = [history_play(START + i, f"Filtered {i}", music_service="youtube.com") for i in range(1, 9)]
        self.now_us = (START + 9) * SECOND_US
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 3):
            self.assertEqual(self.sync().counts["source_filtered"], 8)
            self.rows.append(history_play(START + 7, "Late arrival"))
            overlap_cursors = []
            for step in range(10, 15):
                self.now_us = (START + step) * SECOND_US
                self.rows.append(history_play(START + step, f"Forward {step}"))
                result = self.sync()
                self.assertGreaterEqual(result.accepted_plays, 1)
                self.assertEqual(self.status().covered_through, iso_time(self.now_us))
                overlap_cursors.append(self.sources()[0].checkpoint_json["overlap_through_s"])
        self.assertEqual(overlap_cursors[:3], [START + 2, START + 4, START + 6])
        self.assertEqual(len(self.events()), 6)
        self.assertIn((START + 7) * SECOND_US, [row.listened_at_us for row in self.events()])

    def test_saturated_overlap_does_not_block_forward(self):
        self.link()
        self.now_us = (START + 10) * SECOND_US
        self.sync()
        self.rows = [history_play(START + 5, f"Late {i}", music_service="radio.example") for i in range(3)]
        self.now_us = (START + 11) * SECOND_US
        self.rows.append(history_play(START + 11, "Forward through overlap saturation"))
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 3):
            outcome = self.sync()
        self.assertEqual(outcome.accepted_plays, 1)
        self.assertEqual(outcome.last_error, "incomplete_history")
        self.assertEqual(self.status().covered_through, iso_time(self.now_us))
        self.assertEqual(self.sources()[0].checkpoint_json["overlap_through_s"], START + 4)

    def test_invalid_and_empty_intervals_can_advance_without_accepted_events(self):
        self.link()
        self.now_us = (START + 30) * SECOND_US
        self.history.side_effect = None
        self.history.return_value = [history_play(START + 3, None), {"listened_at": "invalid"}, {"playing_now": True}]
        result = self.sync()
        self.assertEqual(result.counts, {"seen": 3, "invalid": 2, "now_playing": 1})
        self.assertEqual(self.status().covered_through, iso_time(self.now_us))
        self.assertIsNone(self.status().newest_accepted_at)
        self.history.return_value = []
        self.now_us += 10 * SECOND_US
        self.assertEqual(self.sync().accepted_plays, 0)
        self.assertEqual(self.status().last_success_at, iso_time(self.now_us))
        self.assertEqual(self.status().covered_through, iso_time(self.now_us))

    def test_provider_failure_after_partial_fetch_preserves_coverage_and_retries(self):
        self.link()
        self.now_us = (START + 12) * SECOND_US
        self.rows = [history_play(START + i, f"Song {i}") for i in range(6)]
        retry_at = START + 90
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 2):
            # A first complete second is followed by a failed page.
            self.history.side_effect = [self.rows[1::-1], listenbrainz.ListenBrainzError("rate_limited", retry_at=retry_at)]
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "rate_limited"):
                self.sync()
            self.assertEqual(self.events(), [])
            status = self.status()
            self.assertIsNone(status.covered_through)
            self.assertIsNone(status.last_success_at)
            self.assertEqual(status.retry_at, iso_time(retry_at * SECOND_US))
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "rate_limited"):
                self.sync()
            self.assertEqual(self.history.call_count, 2)
            self.now_us = retry_at * SECOND_US
            self.history.side_effect = self._history_page
            self.sync()
        self.assertGreater(len(self.events()), 0)
        self.assertIsNone(self.status().last_error)

    def test_local_quota_deferrals_commit_prefix_and_give_both_lanes_a_page(self):
        self.link()
        self.now_us = (START + 3) * SECOND_US
        self.sync()
        self.rows = [history_play(START + 1, "Late"), history_play(START + 4, "Forward one")]
        slots = 0

        def one_slot(username, *, min_ts, deadline):
            nonlocal slots
            if not slots:
                raise listenbrainz.ListenBrainzError(
                    "rate_limited", retry_at=self.now_us // SECOND_US + 30, local_deferral=True,
                )
            slots -= 1
            return self._history_page(username, min_ts=min_ts, deadline=deadline)

        self.history.side_effect = one_slot
        self.now_us += SECOND_US
        slots = 1
        forward = self.sync()
        self.assertEqual(forward.accepted_plays, 1)
        self.assertEqual(forward.last_error, "rate_limited")
        self.assertTrue(forward.catch_up_remaining)
        self.assertEqual(forward.retry_at, iso_time((START + 34) * SECOND_US))
        self.assertEqual(self.status().covered_through, iso_time((START + 4) * SECOND_US))

        self.rows.append(history_play(START + 5, "Forward two"))
        self.now_us += 30 * SECOND_US
        slots = 1
        overlap = self.sync()
        self.assertEqual(overlap.accepted_plays, 1)
        self.assertEqual(self.status().covered_through, iso_time((START + 4) * SECOND_US))

        self.now_us += 30 * SECOND_US
        slots = 1
        self.assertEqual(self.sync().accepted_plays, 1)
        self.assertEqual(self.status().covered_through, iso_time(self.now_us))
        self.assertEqual([event.listened_at_us // SECOND_US for event in self.events()],
                         [START + 4, START + 1, START + 5])

    def test_saturation_stays_visible_when_the_other_lane_is_locally_deferred(self):
        self.link()
        self.sync()
        previous_success = self.status().last_success_at
        self.now_us += SECOND_US
        page = [history_play(START + 1, f"Tied {index}") for index in range(2)]
        self.history.side_effect = [
            page, listenbrainz.ListenBrainzError("rate_limited", retry_at=START + 30, local_deferral=True),
        ]
        with patch.object(listenbrainz, "HISTORY_PAGE_LIMIT", 2):
            result = self.sync()
        self.assertEqual(result.last_error, "incomplete_history")
        self.assertEqual(result.retry_at, iso_time((START + 30) * SECOND_US))
        self.assertEqual(self.status().last_success_at, previous_success)
        with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "rate_limited"):
            self.sync()

    def test_observability_reports_committed_counts_without_native_evidence(self):
        with capture_logs() as logs:
            self.link()
            self.rows = [history_play(START, "Native title"), history_play(START, "Filtered title", music_service="elsewhere")]
            self.sync()
        acquisition = next(row for row in logs if row["event"] == "operation_finished"
                           and row["operation_type"] == "acquisition")
        self.assertTrue(acquisition["checkpoint_committed"])
        self.assertEqual(acquisition["committed_accepted_rows"], 1)
        self.assertEqual(acquisition["committed_source_filtered_rows"], 1)
        for native in ("Native title", "Filtered title", "private-proof"):
            self.assertNotIn(native, repr(logs))

    def test_concurrent_polls_commit_one_checkpoint(self):
        self.link()
        barrier = Barrier(2)

        def page(username, *, min_ts, deadline):
            barrier.wait(timeout=5)
            return self._history_page(username, min_ts=min_ts, deadline=deadline)

        def attempt(_):
            try:
                return self.sync().accepted_plays
            except SourceConflict:
                return None

        self.rows = [history_play(START)]
        self.history.side_effect = page
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(attempt, range(2)))
        self.assertCountEqual(results, [1, None])
        self.assertEqual(len(self.events()), 1)

    def test_not_found_requires_reverification_and_preserves_coverage(self):
        self.link()
        self.sync()
        covered = self.status().covered_through
        self.history.side_effect = listenbrainz.ListenBrainzError("account_not_found")
        self.now_us += SECOND_US
        for _ in range(2):
            with self.assertRaisesRegex(listenbrainz.ListenBrainzError, "account_not_found"):
                self.sync()
        self.assertEqual(self.history.call_count, 2)
        self.assertEqual(self.status().last_error, "account_not_found")
        self.assertEqual(self.link().covered_through, covered)
        self.history.side_effect = self._history_page
        self.sync()
        self.assertIsNone(self.status().last_error)

    def test_interruption_after_commit_replays_once_and_keeps_first_mapping(self):
        self.link()
        self.rows = [history_play(START, track_id="Fixture")]
        with patch.object(polling, "run_due_resolution", side_effect=Interrupted), self.assertRaises(Interrupted):
            self.sync()
        first_report = self.events()[0].original_report_json
        self.rows[0] = history_play(START, track_id="Fixture", mapping={"release_mbid": mbid(42)})
        self.now_us += SECOND_US
        self.assertEqual(self.sync().duplicate_plays, 1)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0].original_report_json, first_report)


class ListenBrainzApiTests(ListenBrainzWorkflowFixture):
    def test_owner_routes_secret_redaction_and_connection_contract(self):
        with self.sessions.begin() as session:
            accounts = AccountRepository(session)
            owner = stage_session(accounts, account_id=1)
            other = stage_session(accounts, account_id=2)
        with self.engine.begin() as session:
            session.exec_driver_sql("UPDATE users SET spotify_sync_enabled=0 WHERE id=1")
        owner_headers = {"Authorization": f"Bearer {owner}"}
        other_headers = {"Authorization": f"Bearer {other}"}
        base = "/api/users/profile-1/listenbrainz"
        secret = "private-proof"
        with patch.dict("os.environ", {
            "DATABASE_URL": f"sqlite:///{self.path}", "DATA_DIR": self.temp.name, "MEDIA_DIR": self.temp.name,
            "IMPORT_RECOVERY_ENABLED": "false",
        }), TestClient(create_app()) as client, capture_logs() as logs:
            spotify = client.get("/api/users/profile-1/spotify/status", headers=owner_headers)
            self.assertFalse(spotify.json()["spotify_sync_eligible"])
            self.assertEqual(client.post(f"{base}/sync", headers=owner_headers).status_code, 409)
            self.assertEqual(client.get(f"{base}/status").status_code, 401)
            for method, path in (("GET", "/status"), ("POST", "/sync"), ("POST", "/connect"), ("DELETE", "")):
                denied = client.request(method, base + path, headers=other_headers, json={"token": secret})
                self.assertEqual(denied.status_code, 403)
            malformed = client.post(f"{base}/connect", headers=owner_headers, json={"token": {"wrong": secret}})
            self.assertEqual(malformed.status_code, 422)
            self.assertNotIn(secret, malformed.text)
            self.proof.assert_not_called()
            self.proof.side_effect = listenbrainz.ListenBrainzError("invalid_token")
            invalid = client.post(f"{base}/connect", headers=owner_headers, json={"token": secret})
            self.assertEqual(invalid.status_code, 400)
            self.assertNotIn(secret, invalid.text)
            self.proof.side_effect = None
            connected = client.post(f"{base}/connect", headers=owner_headers, json={"token": secret})
            self.assertEqual(connected.status_code, 200, connected.text)
            self.assertEqual(connected.json()["username"], "fixture")
            self.assertNotIn(secret, connected.text)
            self.assertNotIn(secret, repr(logs))
            self.assertNotIn(secret, repr(self.sources()[0].checkpoint_json))
            self.assertEqual(client.post(f"{base}/sync", headers=owner_headers).json()["accepted_plays"], 0)
            self.assertEqual(client.delete(base, headers=owner_headers).status_code, 204)
            self.assertEqual(client.delete(base, headers=owner_headers).status_code, 204)
            self.assertFalse(client.get(f"{base}/status", headers=owner_headers).json()["connected"])
