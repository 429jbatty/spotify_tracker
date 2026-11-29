from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import session_factory_for
from backend.app.database.models import Account, User
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.services import spotify_tracking_service
from tests.database_helpers import create_schema


class SpotifyTrackingFixture(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.database_url = f"sqlite:///{Path(self.directory) / 'tracking.sqlite'}"
        self.engine = create_schema(self.database_url)
        self.addCleanup(self.engine.dispose)
        self.sessions = session_factory_for(self.engine)
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.old = (now - timedelta(days=3)).isoformat()
        self.first = (now - timedelta(minutes=3)).isoformat()
        self.second = (now - timedelta(minutes=2)).isoformat()
        self.third = (now - timedelta(minutes=1)).isoformat()
        with self.sessions() as session:
            account = Account(email="owner@example.test", password_hash="fixture", created_at=self.old)
            session.add(account)
            session.flush()
            self.actor_id = account.id
            self.user_id = self.create_connected_user(session, "listener", self.actor_id)
            user = session.get(User, self.user_id)
            self.profile = AuthorizedProfile(user.id, user.profile_uuid, user.slug, self.actor_id)
        self.spotify_client = stack.enter_context(patch.object(spotify_tracking_service, "SpotifyAPI"))
        self.metadata = stack.enter_context(patch("album_metadata_service.get_album_metadata", return_value={}))
        self.spotify = self.spotify_client.return_value
        self.spotify.fetch_album_metadata.return_value = {"album_type": "album", "total_tracks": 1}
        self.spotify.fetch_recent_tracks.return_value = []

    def create_connected_user(self, session, slug, owner_account_id=None):
        user = UserRepository(session).create_user(
            slug=slug, display_name=slug, owner_account_id=owner_account_id,
        )
        user_id = user.id
        user.spotify_sync_enabled = True
        SpotifyCredentialsRepository(session).upsert_credentials(
            user_id=user_id, refresh_token="fixture-secret", spotify_user_id="provider-a",
        )
        return user_id

    def run_sync(self, slug="listener", *, manual=False):
        if manual:
            return spotify_tracking_service.sync_owned_profile(self.profile, open_session=self.sessions)
        return spotify_tracking_service.sync_scheduled_profile(slug, open_session=self.sessions)

    def play(self, timestamp, *, spotify_album_id="record", title="Record", track_id="track"):
        return {
            "track_spid": track_id, "album_id": spotify_album_id, "album_name": title,
            "artist": "Artist", "played_at": timestamp,
        }

    def partial(self, timestamp, *, title="Record", total_tracks=1):
        return {
            "album_name": title, "artist": "Artist", "total_tracks": total_tracks,
            "played_tracks": ["track"], "first_played": timestamp, "last_played": timestamp,
        }

    def state(self, user_id=None):
        with self.sessions() as session:
            user = session.get(User, user_id or self.user_id)
            return AlbumStateRepository(session, user).load()

    def snapshot(self, slug="listener"):
        with self.sessions() as session:
            begin_read(session)
            return SpotifyTrackingRepository(session).read_snapshot(slug)

    def add_album(self, session, *, title="Record", group=None, user_id=None, source="manual"):
        result = AlbumLibrary(session, session.get(User, user_id or self.user_id)).add_album({
            "artist": "Artist", "name": title, "release_group_mbid": group, "source": source,
        }, self.old)
        return result.change.album_id

    def restore_progress(self, partials, cursor=None):
        state = self.state()
        state.update(last_checked=cursor, albums_in_progress=partials)
        with self.sessions() as session:
            AlbumStateRepository(session, session.get(User, self.user_id)).replace(state)
