import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from spotipy.cache_handler import MemoryCacheHandler
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import connect_spotify_fixture
from tests.listening_persistence_fixture import upgrade
from backend.app.database.engine import get_engine
from tests.google_account_fixture import create_google_account, stage_google_session
from backend.app.database.repositories.spotify_credentials_repository import (
    SpotifyCredentialsRepository,
)
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.models import SpotifyOAuthState, User
from backend.app.services.auth import entrypoints as auth
from backend.app.services import spotify_oauth_service


def target_schema(database_url):
    engine = get_engine(database_url)
    upgrade(engine)
    return engine


class FakeOAuth:
    def get_access_token(self, code=None, as_dict=True, check_cache=True):
        return {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "scope": "user-read-recently-played",
        }


class FakeSpotify:
    def __init__(self, auth):
        self.auth = auth

    def current_user(self):
        return {"id": "spotify-user-id"}


class FakeSpotifyUnregisteredUser:
    def __init__(self, auth):
        self.auth = auth

    def current_user(self):
        raise SpotifyException(
            403,
            -1,
            "The user is not registered for this application. "
            "Please check your settings on https://developer.spotify.com/dashboard.",
        )


class SpotifyOAuthServiceTests(unittest.TestCase):
    def test_callback_exchanges_code_with_in_memory_oauth_and_stores_credentials(self):
        settings = {
            "SPOTIFY_CLIENT_ID": "app-id",
            "SPOTIFY_CLIENT_SECRET": "app-secret",
            "SPOTIFY_REDIRECT_URI": "https://example.test/callback",
        }
        with tempfile.TemporaryDirectory() as temp_dir, patch.dict("os.environ", settings):
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            engine = target_schema(database_url)
            session_factory = sessionmaker(
                bind=engine,
                autoflush=False,
                autocommit=False,
            )

            with session_factory() as session:
                account = create_google_account(session, email="friend@example.com")
                user = UserRepository(session).stage_user(
                    slug="friend",
                    display_name="Friend",
                    owner_account_id=account.id,
                )
                user_id = user.id
                user.spotify_sync_enabled = True
                auth_url = spotify_oauth_service.authorize_url(
                    session, user_id=user_id, account_id=account.id,
                )
                authorization = parse_qs(urlsplit(auth_url).query)
                self.assertEqual(authorization["client_id"], ["app-id"])
                self.assertEqual(authorization["redirect_uri"], ["https://example.test/callback"])
                self.assertEqual(authorization["scope"], ["user-read-recently-played"])
                self.assertEqual(authorization["show_dialog"][0].lower(), "true")
                state, = authorization["state"]

            with session_factory() as session, patch.object(
                SpotifyOAuth, "get_access_token", autospec=True, return_value=FakeOAuth().get_access_token(),
            ) as exchange, patch.object(spotify_oauth_service, "Spotify", wraps=FakeSpotify) as provider:
                user_slug = spotify_oauth_service.connect_user_from_callback(
                    session, code="callback-code", state=state,
                )
                oauth = exchange.call_args.args[0]
                exchange.assert_called_once_with(oauth, code="callback-code", as_dict=True, check_cache=False)
                self.assertIsInstance(oauth.cache_handler, MemoryCacheHandler)
                self.assertEqual(oauth.client_id, "app-id")
                self.assertEqual(oauth.client_secret, "app-secret")
                self.assertEqual(oauth.redirect_uri, "https://example.test/callback")
                self.assertEqual(oauth.scope, "user-read-recently-played")
                self.assertTrue(oauth.show_dialog)
                provider.assert_called_once_with(auth="access-token")
                credentials = SpotifyCredentialsRepository(session).get_for_user(user_id)

        self.assertEqual(user_slug, "friend")
        self.assertEqual(credentials.refresh_token, "refresh-token")
        self.assertEqual(credentials.spotify_user_id, "spotify-user-id")
        self.assertEqual(credentials.scope, "user-read-recently-played")

    def test_callback_rolls_back_credentials_if_oauth_state_cannot_be_consumed(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = target_schema(f"sqlite:///{Path(directory) / 'tracker.sqlite'}")
            self.addCleanup(engine.dispose)
            sessions = sessionmaker(bind=engine, autoflush=False)
            state_hash = spotify_oauth_service._state_hash("callback-state")
            with sessions() as session:
                account = create_google_account(session, email="friend@example.com")
                user = UserRepository(session).stage_user(
                    slug="friend", display_name="Friend", owner_account_id=account.id,
                )
                user_id = user.id
                user.spotify_sync_enabled = True
                SpotifyCredentialsRepository(session).create_oauth_state(
                    user_id=user_id, account_id=account.id, state_hash=state_hash,
                    created_at=datetime.now(timezone.utc).isoformat(),
                )

            with engine.begin() as connection:
                connection.exec_driver_sql(
                    "CREATE TRIGGER reject_oauth_delete BEFORE DELETE ON spotify_oauth_states "
                    "BEGIN SELECT RAISE(ABORT, 'fixture refuses state deletion'); END"
                )
            with sessions() as session, patch.object(
                spotify_oauth_service, "create_spotify_oauth", return_value=FakeOAuth(),
            ), patch.object(spotify_oauth_service, "Spotify", FakeSpotify):
                with self.assertRaises(IntegrityError):
                    spotify_oauth_service.connect_user_from_callback(
                        session, code="callback-code", state="callback-state",
                    )

            with sessions() as session:
                repository = SpotifyCredentialsRepository(session)
                self.assertIsNone(repository.get_for_user(user_id))
                self.assertIsNotNone(repository.find_oauth_state(state_hash))

    def test_callback_rechecks_ownership_eligibility_and_state_after_provider_exchange(self):
        for change, error in (
            ("owner", KeyError), ("grant", PermissionError), ("inactive", PermissionError), ("state", KeyError),
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                engine = target_schema(f"sqlite:///{Path(directory) / 'tracker.sqlite'}")
                self.addCleanup(engine.dispose)
                sessions = sessionmaker(bind=engine, autoflush=False)
                state_hash = spotify_oauth_service._state_hash("callback-state")
                with sessions() as session:
                    account = create_google_account(session, email="owner@example.test")
                    user = UserRepository(session).stage_user(
                        slug="listener", display_name="Listener", owner_account_id=account.id,
                    )
                    user_id = user.id
                    user.spotify_sync_enabled = True
                    SpotifyCredentialsRepository(session).create_oauth_state(
                        user_id=user_id, account_id=account.id, state_hash=state_hash,
                        created_at=datetime.now(timezone.utc).isoformat(),
                    )

                class ChangedWhileFetching(FakeSpotify):
                    def current_user(self):
                        with sessions() as session:
                            if change == "owner":
                                session.get(User, user_id).owner_account_id = None
                            elif change == "grant":
                                session.get(User, user_id).spotify_sync_enabled = False
                            elif change == "inactive":
                                session.get(User, user_id).is_active = False
                            else:
                                session.delete(SpotifyCredentialsRepository(session).find_oauth_state(state_hash))
                            session.commit()
                        return super().current_user()

                with sessions() as session, patch.object(
                    spotify_oauth_service, "create_spotify_oauth", return_value=FakeOAuth(),
                ), patch.object(spotify_oauth_service, "Spotify", ChangedWhileFetching):
                    with self.assertRaises(error):
                        spotify_oauth_service.connect_user_from_callback(
                            session, code="callback-code", state="callback-state",
                        )
                with sessions() as session:
                    self.assertIsNone(SpotifyCredentialsRepository(session).get_for_user(user_id))

    def test_callback_rejects_ineligible_profile_without_calling_spotify(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            engine = target_schema(database_url)
            session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

            with session_factory() as session:
                account = create_google_account(session, email="ineligible@example.com")
                user = UserRepository(session).stage_user(
                    slug="ineligible",
                    display_name="Ineligible",
                    owner_account_id=account.id,
                )
                user_id = user.id
                session.add(
                    SpotifyOAuthState(
                        user_id=user.id,
                        account_id=account.id,
                        state_hash=spotify_oauth_service._state_hash("ineligible-state"),
                        created_at=datetime.now(timezone.utc).isoformat(),
                    )
                )
                session.commit()

            with session_factory() as session:
                with patch.object(spotify_oauth_service, "create_spotify_oauth") as oauth:
                    with self.assertRaises(PermissionError):
                        spotify_oauth_service.connect_user_from_callback(
                            session,
                            code="callback-code",
                            state="ineligible-state",
                        )
                self.assertFalse(oauth.called)
                self.assertIsNone(
                    session.query(SpotifyOAuthState).filter_by(
                        state_hash=spotify_oauth_service._state_hash("ineligible-state")
                    ).one_or_none()
                )
                self.assertIsNone(
                    SpotifyCredentialsRepository(session).get_for_user(user_id)
                )

    def test_pending_callback_cannot_undo_disconnect_or_a_completed_connection(self):
        for operation in ("disconnect with credentials", "disconnect without credentials", "newer callback"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                engine = target_schema(f"sqlite:///{Path(directory) / 'tracker.sqlite'}")
                self.addCleanup(engine.dispose)
                sessions = sessionmaker(bind=engine, autoflush=False)
                with sessions() as session:
                    account = create_google_account(session, email="owner@example.test")
                    authorization = f"Bearer {stage_google_session(session, account=account)}"
                    user = UserRepository(session).stage_user(
                        slug="listener", display_name="Listener", owner_account_id=account.id,
                    )
                    user_id = user.id
                    user.spotify_sync_enabled = True
                    repository = SpotifyCredentialsRepository(session)
                    if operation == "disconnect with credentials":
                        connect_spotify_fixture(session, user_id=user_id, refresh_token="prior-token")
                    for state in ("old-state", "new-state"):
                        repository.create_oauth_state(
                            user_id=user_id, account_id=account.id,
                            state_hash=spotify_oauth_service._state_hash(state),
                            created_at=datetime.now(timezone.utc).isoformat(),
                        )

                class DelayedCallback(FakeSpotify):
                    def current_user(self):
                        with sessions() as session:
                            if operation == "newer callback":
                                with patch.object(spotify_oauth_service, "Spotify", FakeSpotify):
                                    spotify_oauth_service.connect_user_from_callback(
                                        session, code="new-code", state="new-state",
                                    )
                            else:
                                profile = auth.require_profile_owner(
                                    session, user_slug="listener", authorization=authorization,
                                )
                                spotify_oauth_service.disconnect_profile(session, profile)
                        return {"id": "stale-account"}

                with sessions() as session, patch.object(
                    spotify_oauth_service, "create_spotify_oauth", return_value=FakeOAuth(),
                ), patch.object(spotify_oauth_service, "Spotify", DelayedCallback):
                    with self.assertRaises(KeyError):
                        spotify_oauth_service.connect_user_from_callback(
                            session, code="old-code", state="old-state",
                        )
                with sessions() as session:
                    repository = SpotifyCredentialsRepository(session)
                    credentials = repository.get_for_user(user_id)
                    if operation == "newer callback":
                        self.assertEqual(credentials.spotify_user_id, "spotify-user-id")
                    else:
                        self.assertIsNone(credentials)
                    self.assertIsNone(repository.find_oauth_state(spotify_oauth_service._state_hash("old-state")))

    def test_callback_cannot_save_credentials_to_a_recreated_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = target_schema(f"sqlite:///{Path(directory) / 'tracker.sqlite'}")
            self.addCleanup(engine.dispose)
            sessions = sessionmaker(bind=engine, autoflush=False)
            state_hash = spotify_oauth_service._state_hash("pending-state")
            created_at = datetime.now(timezone.utc).isoformat()

            with sessions() as session:
                account = create_google_account(session, email="owner@example.test")
                user = UserRepository(session).stage_user(
                    slug="listener", display_name="Listener", owner_account_id=account.id,
                )
                user_id, account_id, original_uuid = user.id, account.id, user.profile_uuid
                user.spotify_sync_enabled = True
                SpotifyCredentialsRepository(session).create_oauth_state(
                    user_id=user_id, account_id=account_id, state_hash=state_hash, created_at=created_at,
                )

            def provider_lookup():
                with sessions() as session:
                    repository = SpotifyCredentialsRepository(session)
                    repository.discard_oauth_state(repository.find_oauth_state(state_hash))
                    session.execute(delete(User).where(User.id == user_id))
                    session.flush()
                    replacement = User(
                        id=user_id, slug="listener", display_name="Replacement",
                        owner_account_id=account_id, spotify_sync_enabled=True,
                    )
                    session.add(replacement)
                    # Reuse the state too, making the profile UUID the only changed guard.
                    session.flush()
                    repository.create_oauth_state(
                        user_id=user_id, account_id=account_id, state_hash=state_hash, created_at=created_at,
                    )
                    self.assertNotEqual(replacement.profile_uuid, original_uuid)
                return {"id": "stale-provider-account"}

            with sessions() as session, patch.object(
                spotify_oauth_service, "create_spotify_oauth", return_value=FakeOAuth(),
            ), patch.object(spotify_oauth_service, "Spotify") as provider:
                provider.return_value.current_user.side_effect = provider_lookup
                with self.assertRaisesRegex(KeyError, "state does not belong"):
                    spotify_oauth_service.connect_user_from_callback(session, code="callback-code", state="pending-state")
            with sessions() as session:
                self.assertIsNone(SpotifyCredentialsRepository(session).get_for_user(user_id))

    def test_callback_returns_friendly_error_for_unregistered_spotify_user(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            engine = target_schema(database_url)
            session_factory = sessionmaker(
                bind=engine,
                autoflush=False,
                autocommit=False,
            )

            with session_factory() as session:
                account = create_google_account(session, email="friend@example.com")
                user = UserRepository(session).stage_user(
                    slug="friend",
                    display_name="Friend",
                    owner_account_id=account.id,
                )
                user.spotify_sync_enabled = True
                session.add(
                    SpotifyOAuthState(
                        user_id=user.id,
                        account_id=account.id,
                        state_hash=spotify_oauth_service._state_hash("callback-state"),
                        created_at=datetime.now(timezone.utc).isoformat(),
                    )
                )
                session.commit()

            with session_factory() as session:
                with patch.object(spotify_oauth_service, "create_spotify_oauth", return_value=FakeOAuth()):
                    with patch.object(
                        spotify_oauth_service,
                        "Spotify",
                        FakeSpotifyUnregisteredUser,
                    ):
                        with self.assertRaises(LookupError) as exc:
                            spotify_oauth_service.connect_user_from_callback(
                                session,
                                code="callback-code",
                                state="callback-state",
                            )

        self.assertIn("not allowed to use the app yet", str(exc.exception))


if __name__ == "__main__":
    unittest.main()
