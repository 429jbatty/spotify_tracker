from datetime import datetime, timezone
from unittest.mock import Mock, patch

from sqlalchemy import create_engine, delete, func, select
from structlog.testing import capture_logs

from backend.app.authorization import AuthorizedProfile
from backend.app.database.models import Album, AlbumCreditFact, AlbumListen, User, UserAppState
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.database.repositories.spotify_tracking_state import CHECKPOINT_ACCOUNT, TRACKING_GENERATION
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.schema import initialize_database
from backend.app.database.transactions import begin_write
from backend.app.services.spotify_tracking import entrypoints
from backend.app.services.spotify_tracking.models import TrackingConflict, TrackingFailed
from backend.app.services.spotify_tracking.workflow import run_tracking
from tests.database_helpers import connect_spotify_fixture, ensure_test_profile
from tests.spotify_tracking_fixture import SpotifyTrackingFixture


class SpotifyTransitionTests(SpotifyTrackingFixture):
    def credentials(self):
        with self.sessions() as session:
            return SpotifyCredentialsRepository(session).get_for_user(self.user_id)

    def replace_credentials(self, account_id):
        with self.sessions() as session:
            connect_spotify_fixture(
                session, user_id=self.user_id, refresh_token="replacement-token", spotify_user_id=account_id,
            )

    def disconnect(self):
        with self.sessions() as session:
            begin_write(session)
            SpotifyCredentialsRepository(session).delete_for_user(self.user_id)

    def test_replacements_reset_progress_unless_the_known_origin_matches(self):
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        self.run_sync()
        self.seed_progress({"partial": self.partial(self.first)}, cursor=self.first)
        current = self.snapshot()
        successful_sync = self.credentials().last_successful_sync_at
        self.spotify.fetch_recent_tracks.side_effect = RuntimeError("provider-secret")
        with self.assertRaises(TrackingFailed):
            self.run_sync()
        self.assertIsNotNone(self.credentials().last_sync_error)

        self.replace_credentials("provider-a")
        retained = self.snapshot()
        self.assertEqual((retained.cursor, retained.partials), (current.cursor, current.partials))
        self.assertNotEqual(retained.guard.generation, current.guard.generation)
        self.assertEqual(self.credentials().last_successful_sync_at, successful_sync)
        self.assertIsNone(self.credentials().last_sync_error)

        self.disconnect()
        disconnected = self.snapshot()
        self.assertIsNone(self.credentials())
        self.assertEqual(disconnected.account, retained.account)
        self.assertEqual((disconnected.cursor, disconnected.partials), (retained.cursor, retained.partials))
        self.assertNotEqual(disconnected.guard.generation, retained.guard.generation)
        self.disconnect()
        self.assertEqual(self.snapshot().guard.generation, disconnected.guard.generation)

        self.seed_progress({"partial": self.partial(self.second)}, cursor=self.second)
        self.assertEqual(self.snapshot().account, disconnected.account)
        self.replace_credentials("provider-a")
        self.assertEqual(self.snapshot().cursor, self.second)
        self.assertIsNone(self.credentials().last_successful_sync_at)

        for account_id in ("provider-b", None, None, "provider-a"):
            with self.subTest(account_id=account_id):
                self.seed_progress({"partial": self.partial(self.third)}, cursor=self.third)
                self.replace_credentials(account_id)
                reset = self.snapshot()
                self.assertTrue(reset.account.is_recorded)
                self.assertEqual(reset.account.spotify_user_id, account_id)
                self.assertEqual((reset.cursor, reset.partials), (None, {}))
                self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [self.first])

    def test_same_unknown_connection_reuses_progress(self):
        self.replace_credentials(None)
        self.seed_progress({"partial": self.partial(self.first)}, cursor=self.first)
        self.assertTrue(self.snapshot().account.is_recorded)
        self.assertIsNone(self.snapshot().account.spotify_user_id)
        self.assertEqual(self.run_sync()["completed_albums"], 1)
        self.spotify.fetch_recent_tracks.assert_called_once_with(self.first)
        self.assertIsNone(self.snapshot().account.spotify_user_id)
        self.assertEqual(self.state()["last_checked"], self.first)

    def test_legacy_checkpoint_keeps_cursor_without_replaying_or_completing_old_partials(self):
        self.seed_progress({"partial": self.partial(self.third, total_tracks=2)}, cursor=self.third)
        with self.sessions() as session:
            album_id = self.add_album(session)
            AlbumLibrary(session, session.get(User, self.user_id)).add_listen(album_id, self.second)
            session.execute(delete(UserAppState).where(
                UserAppState.user_id == self.user_id,
                UserAppState.key.in_([TRACKING_GENERATION, CHECKPOINT_ACCOUNT]),
            ))
            session.commit()
        initialize_database(self.engine)

        self.spotify.fetch_recent_tracks.side_effect = RuntimeError("first sync failed")
        with self.assertRaises(TrackingFailed):
            self.run_sync()
        first_attempt = self.snapshot()
        self.assertIsNone(first_attempt.guard.generation)
        self.assertEqual(self.credentials().last_sync_error, str(TrackingFailed()))
        self.assertFalse(first_attempt.account.is_recorded)
        self.assertEqual((first_attempt.cursor, first_attempt.partials), (
            self.third, {"partial": self.partial(self.third, total_tracks=2)},
        ))
        initialize_database(self.engine)
        self.assertEqual(self.snapshot().guard.generation, first_attempt.guard.generation)

        recent = [self.play(self.first), self.play(self.second, track_id="other"), self.play(self.third)]
        self.spotify.fetch_album_facts.return_value = {"album_type": "album", "total_tracks": 2}
        self.spotify.fetch_recent_tracks.side_effect = lambda cursor: [
            play for play in recent if cursor is None or play["played_at"] > cursor
        ]
        self.assertEqual(self.run_sync()["completed_albums"], 0)
        self.spotify.fetch_recent_tracks.assert_called_with(self.third)
        checkpointed = self.snapshot()
        self.assertIsNotNone(checkpointed.guard.generation)
        self.assertEqual(checkpointed.account.spotify_user_id, "provider-a")
        self.assertEqual((checkpointed.cursor, checkpointed.partials), (self.third, {}))
        self.assertEqual(self.state()["completed_albums"]["Artist - Record"]["listen_history"], [self.old, self.second])

    def test_legacy_missing_or_invalid_cursor_only_establishes_baseline(self):
        for cursor in (None, "invalid"):
            with self.subTest(cursor=cursor):
                self.seed_progress({"partial": self.partial(self.first)}, cursor=cursor)
                with self.sessions() as session:
                    session.execute(delete(UserAppState).where(
                        UserAppState.user_id == self.user_id, UserAppState.key == CHECKPOINT_ACCOUNT,
                    ))
                    session.commit()
                self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
                self.assertEqual(self.run_sync()["completed_albums"], 0)
                self.assertEqual((self.snapshot().cursor, self.snapshot().partials), (self.first, {}))
                self.assertEqual(self.state()["completed_albums"], {})
        self.spotify.fetch_album_facts.assert_not_called()

    def test_empty_legacy_fetch_still_sets_a_cursor_for_the_next_run(self):
        with self.sessions() as session:
            session.execute(delete(UserAppState).where(
                UserAppState.user_id == self.user_id, UserAppState.key == CHECKPOINT_ACCOUNT,
            ))
            session.commit()
        before = datetime.now(timezone.utc)
        self.assertEqual(self.run_sync()["completed_albums"], 0)
        cursor = self.snapshot().cursor
        self.assertGreaterEqual(datetime.fromisoformat(cursor), before)
        self.run_sync()
        self.spotify.fetch_recent_tracks.assert_called_with(cursor)

    def test_inconsistent_checkpoint_origin_conflicts_before_fetch(self):
        old_generation = self.snapshot().guard.generation
        with self.sessions() as session:
            begin_write(session)
            spotify_tracking_state.stage_checkpoint_account(session, self.user_id, "different-account")
            session.commit()
        with self.assertRaises(TrackingConflict):
            self.run_sync()
        self.spotify_client.assert_not_called()
        self.assertEqual(self.snapshot().guard.generation, old_generation)
        self.assertIsNone(self.credentials().last_sync_error)

    def test_lost_manual_scope_or_job_eligibility_fences_pending_runs(self):
        for field, new_value, manual in (
            ("owner_account_id", None, True), ("spotify_sync_enabled", False, True), ("is_active", False, False),
        ):
            with self.subTest(field=field):
                with self.sessions() as session:
                    user = session.get(User, self.user_id)
                    original_value = getattr(user, field)

                def change_access(_cursor):
                    with self.sessions() as session:
                        setattr(session.get(User, self.user_id), field, new_value)
                        session.commit()
                    return [self.play(self.first)]

                self.spotify.fetch_recent_tracks.side_effect = change_access
                with self.assertRaises(TrackingConflict):
                    self.run_sync(manual=manual)
                self.assertEqual(self.state()["completed_albums"], {})
                self.assertIsNone(self.credentials().last_sync_error)
                with self.sessions() as session:
                    setattr(session.get(User, self.user_id), field, original_value)
                    session.commit()

    def test_replacement_reconnection_and_profile_id_reuse_fence_old_work(self):
        for changed in ("replace", "reconnect", "recreate"):
            with self.subTest(changed=changed):
                previous = self.snapshot()

                def change_connection(_cursor):
                    if changed == "reconnect":
                        self.disconnect()
                    if changed == "recreate":
                        with self.sessions() as session:
                            UserRepository(session).delete_profile("listener")
                            new_id = self.create_connected_user(session, "listener", self.actor_id)
                            self.assertEqual(new_id, self.user_id)
                    else:
                        self.replace_credentials("provider-a")
                    return [self.play(self.first)]

                self.spotify.fetch_recent_tracks.side_effect = change_connection
                with self.assertRaises(TrackingConflict):
                    self.run_sync(manual=True)
                self.assertEqual(self.state()["completed_albums"], {})
                self.assertIsNone(self.state()["last_checked"])
                self.assertNotEqual(self.snapshot().guard.generation, previous.guard.generation)
                self.assertIsNone(self.credentials().last_sync_error)

    def test_invalid_tracking_contexts_are_rejected_before_opening_sessions(self):
        sessions = Mock()
        with self.assertRaises(TypeError):
            entrypoints.sync_owned_profile("listener", open_session=sessions)
        with self.assertRaises(TypeError):
            entrypoints.sync_scheduled_profile(self.profile, open_session=sessions)
        with self.assertRaises(TypeError):
            run_tracking(object(), sessions)
        with self.assertRaises(TypeError):
            AuthorizedProfile(self.user_id, self.profile.profile_uuid, "listener", None)
        sessions.assert_not_called()
        self.spotify_client.assert_not_called()

    def test_uuid_fences_both_modes_when_replacement_reuses_all_previous_guard_values(self):
        for manual in (True, False):
            with self.subTest(manual=manual):
                before = self.snapshot()
                with self.sessions() as session:
                    user = session.get(User, self.user_id)
                    self.profile = AuthorizedProfile(user.id, user.profile_uuid, user.slug, user.owner_account_id)

                def replace_profile(_cursor):
                    with self.sessions() as session:
                        UserRepository(session).delete_profile("listener")
                        self.assertEqual(self.create_connected_user(session, "listener", self.actor_id), self.user_id)
                        generation = session.scalar(select(UserAppState).where(
                            UserAppState.user_id == self.user_id, UserAppState.key == TRACKING_GENERATION,
                        ))
                        generation.value = before.guard.generation
                        session.commit()
                    return [self.play(self.first)]

                self.spotify.fetch_recent_tracks.side_effect = replace_profile
                with self.assertRaises(TrackingConflict):
                    self.run_sync(manual=manual)
                current = self.snapshot()
                self.assertNotEqual(current.guard.profile_uuid, before.guard.profile_uuid)
                self.assertEqual(current.guard.generation, before.guard.generation)
                self.assertEqual(current.account, before.account)
                self.assertEqual(self.state()["completed_albums"], {})
                self.assertIsNone(self.credentials().last_sync_error)

    def test_replaced_profile_cannot_receive_an_old_failure_status(self):
        previous = self.snapshot()
        with self.sessions() as session:
            user = session.get(User, self.user_id)
            self.assertEqual(user.profile_uuid, self.profile.profile_uuid)

        def replace_and_fail(_cursor):
            with self.sessions() as session:
                UserRepository(session).delete_profile("listener")
                self.assertEqual(self.create_connected_user(session, "listener", self.actor_id), self.user_id)
                generation = session.scalar(select(UserAppState).where(
                    UserAppState.user_id == self.user_id, UserAppState.key == TRACKING_GENERATION,
                ))
                generation.value = previous.guard.generation
                session.commit()
            raise RuntimeError("provider failed")

        self.spotify.fetch_recent_tracks.side_effect = replace_and_fail
        with self.assertRaises(TrackingFailed):
            self.run_sync()
        self.assertIsNone(self.credentials().last_sync_error)

    def test_staged_listens_credits_progress_and_status_roll_back_on_failure(self):
        self.seed_progress({"older-partial": self.partial(self.first, total_tracks=10)}, cursor=self.first)
        before = self.snapshot()
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.second)]
        self.metadata.return_value = {
            "source": "musicbrainz",
            "tracklist": [{"title": "Track", "credits": [["Producer", "producer"]]}],
        }
        self.spotify.fetch_album_facts.return_value = {"album_type": "album", "total_tracks": 1}

        for owner, method in (
            (SpotifyTrackingRepository, "stage_completed_listen"),
            (CreditRepository, "stage_changed_album_credits"),
            (spotify_tracking_state, "stage_progress"),
            (SpotifyCredentialsRepository, "stage_sync_success"),
            (spotify_tracking_state, "stage_generation"),
        ):
            with self.subTest(method=method):
                original = getattr(owner, method)

                def stage_then_fail(target, *args, **kwargs):
                    original(target, *args, **kwargs)
                    session = target if owner is spotify_tracking_state else target.session
                    session.flush()
                    raise RuntimeError("failure after flush")

                with patch.object(owner, method, autospec=True, side_effect=stage_then_fail):
                    with self.assertRaises(TrackingFailed):
                        self.run_sync()
                after = self.snapshot()
                self.assertEqual((after.guard, after.cursor, after.partials), (
                    before.guard, before.cursor, before.partials,
                ))
                self.assertIsNone(self.credentials().last_successful_sync_at)
                self.assertEqual(self.credentials().last_sync_error, str(TrackingFailed()))
                with self.sessions() as session:
                    for table in (Album, AlbumCreditFact, AlbumListen):
                        self.assertEqual(session.scalar(select(func.count()).select_from(table)), 0)

    def test_error_status_write_failure_does_not_interrupt_batch(self):
        with self.sessions() as session:
            other_id = self.create_connected_user(session, "other")
        self.spotify_client.side_effect = [RuntimeError("provider failed"), self.spotify]
        with patch.dict("os.environ", {"DATABASE_URL": self.database_url}), patch.object(
            SpotifyCredentialsRepository, "stage_sync_error", side_effect=RuntimeError("could not write status"),
        ), capture_logs() as events:
            outcomes = entrypoints.run_tracking_for_all_users()
        self.assertEqual(outcomes["listener"], {"error": str(TrackingFailed())})
        self.assertEqual(outcomes["other"]["tracks_fetched"], 0)
        self.assertTrue(any(event["event"] == "spotify_sync_error_status_write_failed" for event in events))
        self.assertIsNone(self.credentials().last_sync_error)
        with self.sessions() as session:
            self.assertIsNotNone(SpotifyCredentialsRepository(session).get_for_user(other_id).last_successful_sync_at)

    def test_single_profile_job_reuses_one_engine_and_uses_the_tracking_checkpoint(self):
        from backend.app.jobs import track_user
        with self.sessions() as session:
            user = ensure_test_profile(session, slug="sample-profile")
            user_id = user.id
            user.spotify_sync_enabled = True
            connect_spotify_fixture(
                session, user_id=user_id, refresh_token="sample-token", spotify_user_id="sample-account",
            )
        self.spotify.fetch_recent_tracks.return_value = [self.play(self.first)]
        with patch.dict("os.environ", {"DATABASE_URL": self.database_url}), patch(
            "backend.app.database.engine.create_engine", wraps=create_engine,
        ) as engines, patch("sys.argv", ["track_user", "--user-slug", "sample-profile"]):
            track_user.main()
        self.assertEqual(engines.call_count, 1)
        self.assertEqual(self.state(user_id)["completed_albums"]["Artist - Record"]["listen_history"], [self.first])
        self.assertEqual(self.state()["completed_albums"], {})
