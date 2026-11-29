import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema
from backend.app.database.repositories.spotify_credentials_repository import (
    SpotifyCredentialsRepository,
)
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services import spotify_tracking_service
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.services.spotify_tracking.models import TrackingFailed


class FakeSpotifyAPI:
    def __init__(self, credentials):
        self.credentials = credentials

    def fetch_recent_tracks(self, after_timestamp=None):
        return [
            {
                "track_spid": "track-1",
                "track_name": "Track 1",
                "album_id": "spotify-album-id",
                "album_name": "Completed Album",
                "artist": "Artist",
                "played_at": "2026-04-19T10:00:00.000Z",
            },
            {
                "track_spid": "track-2",
                "track_name": "Track 2",
                "album_id": "spotify-album-id",
                "album_name": "Completed Album",
                "artist": "Artist",
                "played_at": "2026-04-19T10:03:00.000Z",
            },
        ]

    def fetch_album_metadata(self, album_id):
        return {"album_type": "album", "total_tracks": 2}


class SpotifyTrackingServiceTests(unittest.TestCase):
    def test_batch_reuses_one_engine_and_continues_after_one_profile_fails(self):
        class EmptyHistory:
            def fetch_recent_tracks(self, after_timestamp):
                return []

        with tempfile.TemporaryDirectory() as temp_dir:
            url = f"sqlite:///{Path(temp_dir) / 'batch.sqlite'}"
            engine = create_schema(url)
            sessions = sessionmaker(bind=engine)
            with sessions() as session:
                for slug in ("first", "second"):
                    user = UserRepository(session).create_user(slug=slug, display_name=slug)
                    user.spotify_sync_enabled = True
                    SpotifyCredentialsRepository(session).upsert_credentials(user_id=user.id, refresh_token=slug)

            with patch.dict("os.environ", {"DATABASE_URL": url}), patch(
                "backend.app.database.engine.create_engine", wraps=create_engine
            ) as engines, patch.object(
                spotify_tracking_service, "SpotifyAPI", side_effect=[RuntimeError("offline"), EmptyHistory()]
            ):
                results = spotify_tracking_service.run_tracking_for_all_users()

            self.assertEqual(results["first"], {"error": str(TrackingFailed())})
            self.assertEqual(results["second"]["tracks_fetched"], 0)
            with sessions() as session:
                users = UserRepository(session)
                credentials = SpotifyCredentialsRepository(session)
                first = credentials.get_for_user(users.require_user_by_slug("first").id)
                second = credentials.get_for_user(users.require_user_by_slug("second").id)
                self.assertEqual(first.last_sync_error, str(TrackingFailed()))
                self.assertIsNone(first.last_successful_sync_at)
                self.assertIsNone(second.last_sync_error)
                self.assertIsNotNone(second.last_successful_sync_at)
            engine.dispose()
            self.assertEqual(engines.call_count, 1)

    def test_spotify_client_failure_reports_initialization_phase(self):
        from structlog.contextvars import get_contextvars

        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            session_factory = sessionmaker(bind=create_schema(database_url), autoflush=False)
            with session_factory() as session:
                user = UserRepository(session).create_user(slug="friend", display_name="Friend")
                user.spotify_sync_enabled = True
                SpotifyCredentialsRepository(session).upsert_credentials(
                    user_id=user.id, refresh_token="refresh-token"
                )
            contexts = []
            with patch.dict("os.environ", {"DATABASE_URL": database_url}), \
                 patch.object(spotify_tracking_service, "SpotifyAPI", side_effect=RuntimeError("offline")), \
                 patch.object(spotify_tracking_service.logger, "error", side_effect=lambda *a, **kw: contexts.append(get_contextvars().copy())):
                with self.assertRaises(RuntimeError):
                    spotify_tracking_service.sync_scheduled_profile("friend", open_session=session_factory)
            self.assertEqual(contexts[0]["sync_phase"], "initialize_spotify_client")
            self.assertFalse(contexts[0]["checkpoint_committed"])

    def test_sync_failure_reports_phase_and_rolls_back_state(self):
        from structlog.contextvars import get_contextvars

        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            session_factory = sessionmaker(bind=create_schema(database_url), autoflush=False)
            with session_factory() as session:
                user = UserRepository(session).create_user(slug="friend", display_name="Friend")
                user.spotify_sync_enabled = True
                SpotifyCredentialsRepository(session).upsert_credentials(
                    user_id=user.id, refresh_token="refresh-token"
                )
            contexts = []
            with patch.dict("os.environ", {"DATABASE_URL": database_url}), \
                 patch.object(spotify_tracking_service, "SpotifyAPI", FakeSpotifyAPI), \
                 patch("album_metadata_service.get_album_metadata", return_value={"artist": "Artist", "name": "Completed Album", "source": "musicbrainz"}), \
                 patch.object(SpotifyTrackingRepository, "stage_sync_success", side_effect=RuntimeError("failure")), \
                 patch.object(spotify_tracking_service.logger, "error", side_effect=lambda *a, **kw: contexts.append(get_contextvars().copy())):
                with self.assertRaises(RuntimeError):
                    spotify_tracking_service.sync_scheduled_profile("friend", open_session=session_factory)
            self.assertEqual(contexts[0]["sync_phase"], "stage_sync_success")
            self.assertFalse(contexts[0]["checkpoint_committed"])
            with session_factory() as session:
                state = AlbumStateRepository(session, UserRepository(session).require_user_by_slug("friend")).load()
                self.assertEqual(state["completed_albums"], {})
                self.assertIsNone(state["last_checked"])

    def test_scheduled_sync_updates_user_scoped_state(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            engine = create_schema(database_url)
            session_factory = sessionmaker(
                bind=engine,
                autoflush=False,
                autocommit=False,
            )
            with session_factory() as session:
                user = UserRepository(session).create_user(
                    slug="friend",
                    display_name="Friend",
                )
                user.spotify_sync_enabled = True
                user_id = user.id
                SpotifyCredentialsRepository(session).upsert_credentials(
                    user_id=user_id,
                    refresh_token="refresh-token",
                )

            with patch.dict("os.environ", {"DATABASE_URL": database_url}):
                with patch.object(spotify_tracking_service, "SpotifyAPI", FakeSpotifyAPI):
                    with patch(
                        "album_metadata_service.get_album_metadata",
                        return_value={
                            "artist": "Artist",
                            "name": "Completed Album",
                            "source": "musicbrainz",
                        },
                    ):
                        result = spotify_tracking_service.sync_scheduled_profile("friend", open_session=session_factory)

            with session_factory() as session:
                loaded = AlbumStateRepository(session, UserRepository(session).require_user_by_slug("friend")).load()
                credentials = SpotifyCredentialsRepository(session).get_for_user(user_id)

        self.assertEqual(result["tracks_fetched"], 2)
        self.assertEqual(result["completed_albums"], 1)
        self.assertEqual(loaded["last_checked"], "2026-04-19T10:03:00.000Z")
        self.assertEqual(loaded["albums_in_progress"], {})
        self.assertEqual(
            loaded["completed_albums"]["Artist - Completed Album"]["listen_history"],
            ["2026-04-19T10:03:00.000Z"],
        )
        self.assertIsNotNone(credentials.last_successful_sync_at)


if __name__ == "__main__":
    unittest.main()
