"""Verify the shared tracking-state operations inside caller-owned transactions."""

from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select

from backend.app.database.engine import session_factory_for
from backend.app.database.models import User
from backend.app.database.repositories import spotify_tracking_state as state
from backend.app.database.repositories.spotify_tracking_records import CheckpointAccount
from backend.app.database.transactions import begin_read, begin_write
from tests.database_helpers import create_schema


class SpotifyTrackingStateTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        database = Path(temp_dir.name) / "tracking-state.sqlite"
        engine = create_schema(f"sqlite:///{database}")
        self.addCleanup(engine.dispose)
        self.sessions = session_factory_for(engine)
        with self.sessions() as session:
            listener = User(slug="listener", display_name="Listener")
            other = User(slug="other", display_name="Other")
            session.add_all([listener, other])
            session.flush()
            self.listener_id, self.other_id = listener.id, other.id
            session.commit()

    def test_checkpoint_account_distinguishes_missing_and_explicit_null(self):
        with self.sessions() as session:
            begin_write(session)
            self.assertEqual(state.read_checkpoint_account(session, self.listener_id), CheckpointAccount(False, None))
            state.stage_checkpoint_account(session, self.listener_id, None)
            session.commit()

        with self.sessions() as session:
            begin_read(session)
            self.assertEqual(state.read_checkpoint_account(session, self.listener_id), CheckpointAccount(True, None))
            self.assertEqual(state.read_checkpoint_account(session, self.other_id), CheckpointAccount(False, None))

    def test_staged_progress_and_rotation_are_profile_scoped_and_roll_back(self):
        listener_partials = self.partials("Listener's Album")
        other_partials = self.partials("Other's Album")
        with self.sessions() as session:
            begin_write(session)
            for user_id, cursor, partials, account in (
                (self.listener_id, "first-cursor", listener_partials, "first-account"),
                (self.other_id, "other-cursor", other_partials, "other-account"),
            ):
                state.stage_progress(session, user_id, cursor=cursor, partials=partials)
                state.stage_checkpoint_account(session, user_id, account)
                state.stage_generation(session, user_id)
            session.commit()

        with self.sessions() as session:
            begin_write(session)
            original = self.read_state(session, self.listener_id)
            other = self.read_state(session, self.other_id)
            self.assertTrue(original[3])
            self.assertTrue(other[3])
            self.assertNotEqual(original[3], other[3])
            self.assertEqual(original[:3], ("first-cursor", listener_partials, CheckpointAccount(True, "first-account")))
            self.assertEqual(other[:3], ("other-cursor", other_partials, CheckpointAccount(True, "other-account")))

            state.stage_progress(session, self.listener_id, cursor=None, partials={})
            state.stage_checkpoint_account(session, self.listener_id, None)
            state.stage_generation(session, self.listener_id)
            session.flush()
            updated = self.read_state(session, self.listener_id)
            self.assertEqual(updated[:3], (None, {}, CheckpointAccount(True, None)))
            self.assertNotEqual(updated[3], original[3])
            self.assertEqual(self.read_state(session, self.other_id), other)
            with self.sessions() as observer:
                begin_read(observer)
                self.assertEqual(self.read_state(observer, self.listener_id), original)
            session.rollback()

        with self.sessions() as session:
            begin_read(session)
            self.assertEqual(self.read_state(session, self.listener_id), original)
            self.assertEqual(self.read_state(session, self.other_id), other)

    def read_state(self, session, user_id):
        generation = session.scalar(select(state.generation_value(User.id)).where(User.id == user_id))
        return (
            state.read_cursor(session, user_id),
            state.read_partials(session, user_id),
            state.read_checkpoint_account(session, user_id),
            generation,
        )

    def partials(self, name):
        return {"same-provider-album-id": {
            "album_name": name,
            "artist": "Artist",
            "total_tracks": 2,
            "played_tracks": ["track"],
            "first_played": "2026-04-19T10:00:00Z",
            "last_played": "2026-04-19T10:00:00Z",
        }}
