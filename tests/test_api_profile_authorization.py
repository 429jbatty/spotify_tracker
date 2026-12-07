import tempfile
import unittest
import os
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from backend.app.database.engine import get_engine
from tests.database_helpers import connect_spotify_fixture, create_schema
from tests.google_account_fixture import create_google_account, stage_google_session
from backend.app.main import create_app
from backend.app.database.models import AccountSession, AlbumCreditFact, SpotifyOAuthState, User
from backend.app.database.models.listening import ListeningAlbum
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services import spotify_oauth_service
from backend.app.services.auth import entrypoints as auth, profiles


class ProfileAuthorizationApiTests(unittest.TestCase):
    def _client(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        create_schema(database_url)
        patcher = patch.dict(
            "os.environ",
            {"DATABASE_URL": database_url, "MEDIA_DIR": temp_dir, "DATA_DIR": temp_dir},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return TestClient(create_app())

    def _create_profile(self, client, *, slug, email):
        session_factory = sessionmaker(bind=get_engine(os.environ["DATABASE_URL"]))
        with session_factory() as session:
            account = create_google_account(session, email=email)
            token = stage_google_session(session, account=account)
            session.commit()
        response = client.post(
            "/api/users",
            json={
                "slug": slug,
                "display_name": slug.title(),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotIn("session_token", response.json())
        return {"Authorization": f"Bearer {token}"}

    def _create_album(self, client, *, slug, headers, artist, name):
        with patch(
            "backend.app.services.library.entrypoints.prepare_manual_metadata",
            return_value=None,
        ):
            response = client.post(
                f"/api/users/{slug}/albums",
                json={"artist": artist, "name": name},
                headers=headers,
            )
        self.assertEqual(response.status_code, 201)
        return response.json()["id"]

    def _add_credit_fact(self, temp_dir, album_id, *, person_key):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        session_factory = sessionmaker(bind=create_schema(database_url))
        with session_factory() as session:
            session.add(
                AlbumCreditFact(
                    album_id=album_id,
                    person_key=person_key,
                    person_name="Test Producer",
                    person_mbid=None,
                    identity_resolution="name",
                    ingestion_version="test",
                    raw_role="producer",
                    role_bucket="producer",
                    source_scope="release_group",
                    recording_mbid=None,
                    track_count=1,
                    album_track_count=1,
                    track_share=1.0,
                    quality_flags_json=[],
                    created_at="2026-07-17T00:00:00Z",
                    updated_at="2026-07-17T00:00:00Z",
                )
            )
            session.commit()

    def _album_and_fact_exist(self, temp_dir, album_id):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        session_factory = sessionmaker(bind=create_schema(database_url))
        with session_factory() as session:
            return (
                session.get(ListeningAlbum, album_id) is not None,
                session.scalar(
                    select(AlbumCreditFact.id).where(
                        AlbumCreditFact.album_id == album_id
                    )
                )
                is not None,
            )

    def test_public_and_cross_account_requests_cannot_mutate_a_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            owner_headers = self._create_profile(
                client, slug="owner", email="owner@example.com"
            )
            other_headers = self._create_profile(
                client, slug="other", email="other@example.com"
            )
            current_account = client.get("/api/auth/me", headers=owner_headers)

            anonymous = client.post(
                "/api/users/owner/albums",
                json={"artist": "Artist", "name": "Album"},
            )
            cross_account = client.post(
                "/api/users/owner/albums",
                json={"artist": "Artist", "name": "Album"},
                headers=other_headers,
            )
            with patch(
                "backend.app.services.library.entrypoints.prepare_manual_metadata",
                return_value=None,
            ):
                created = client.post(
                    "/api/users/owner/albums",
                    json={"artist": "Artist", "name": "Album"},
                    headers=owner_headers,
                )
            album_id = created.json()["id"]
            anonymous_delete = client.delete(f"/api/users/owner/albums/{album_id}")
            cross_account_delete = client.delete(
                f"/api/users/owner/albums/{album_id}", headers=other_headers
            )

        self.assertEqual(anonymous.status_code, 401)
        self.assertEqual(cross_account.status_code, 403)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(anonymous_delete.status_code, 401)
        self.assertEqual(cross_account_delete.status_code, 403)
        self.assertEqual(current_account.status_code, 200)
        self.assertEqual(current_account.json(), {
            "email": "owner@example.com",
            "profiles": [{"slug": "owner", "display_name": "Owner"}],
        })

    def test_profile_creation_reuses_original_session_for_owner_access_and_logout(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            owner_headers = self._create_profile(
                client, slug="owner", email="owner@example.com"
            )

            account = client.get("/api/auth/me", headers=owner_headers)
            self.assertEqual(account.json()["profiles"], [{"slug": "owner", "display_name": "Owner"}])
            self.assertEqual(client.get("/api/users/owner/export", headers=owner_headers).status_code, 200)
            with sessionmaker(bind=get_engine(os.environ["DATABASE_URL"]))() as session:
                self.assertEqual(session.scalar(select(func.count()).select_from(AccountSession)), 1)

            logged_out = client.post("/api/auth/logout", headers=owner_headers)
            current_account = client.get("/api/auth/me", headers=owner_headers)
            owner_write = client.post(
                "/api/users/owner/albums",
                json={"artist": "Artist", "name": "Album"},
                headers=owner_headers,
            )

        self.assertEqual(logged_out.status_code, 204)
        self.assertEqual(current_account.status_code, 401)
        self.assertEqual(owner_write.status_code, 401)

    def test_account_that_owns_a_profile_cannot_create_another(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            owner_headers = self._create_profile(
                client, slug="owner", email="owner@example.com"
            )

            second_profile = client.post(
                "/api/users",
                json={"slug": "second-profile", "display_name": "Second Profile"},
                headers=owner_headers,
            )

        self.assertEqual(second_profile.status_code, 409)
        self.assertEqual(
            second_profile.json()["detail"],
            "This Google account already owns a profile.",
        )

    def test_concurrent_profile_creation_conflict_is_reported_as_a_409(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            with sessionmaker(bind=get_engine(os.environ["DATABASE_URL"]))() as session:
                account = create_google_account(session, email="new@example.com")
                account_id = account.id
                token = stage_google_session(session, account=account)
                session.commit()

            writers_ready = Barrier(2, timeout=5)
            begin_write = auth.begin_write

            def start_write(session):
                writers_ready.wait()
                begin_write(session)

            def create(slug):
                return client.post(
                    "/api/users",
                    json={"slug": slug, "display_name": slug},
                    headers={"Authorization": f"Bearer {token}"},
                )

            with patch.object(auth, "begin_write", side_effect=start_write), ThreadPoolExecutor(2) as workers:
                responses = list(workers.map(create, ("new-profile", "another-profile")))
            with client.app.state.session_factory() as session:
                owned = session.scalars(select(User.slug).where(User.owner_account_id == account_id)).all()

        self.assertEqual(sorted(response.status_code for response in responses), [201, 409])
        conflict = next(response for response in responses if response.status_code == 409)
        self.assertEqual(conflict.json()["detail"], "This Google account already owns a profile.")
        created = next(response for response in responses if response.status_code == 201)
        self.assertEqual(owned, [created.json()["slug"]])

    def test_import_and_spotify_owner_operations_reject_public_requests(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            self._create_profile(client, slug="owner", email="owner@example.com")

            import_preview = client.post(
                "/api/users/owner/imports/preview",
                json={"source": "lastfm", "lastfm_username": "owner"},
            )
            import_history = client.get("/api/users/owner/imports")
            upload = client.post(
                "/api/users/owner/imports/spotify/upload",
                files={"file": ("history.zip", b"not authorized", "application/zip")},
            )
            spotify_connect = client.post("/api/users/owner/spotify/connect")
            spotify_status = client.get("/api/users/owner/spotify/status")
            spotify_sync = client.post("/api/users/owner/spotify/sync")
            spotify_disconnect = client.delete("/api/users/owner/spotify")
            export_profile = client.get("/api/users/owner/export")

        for response in (
            import_preview,
            import_history,
            upload,
            spotify_connect,
            spotify_status,
            spotify_sync,
            spotify_disconnect,
            export_profile,
        ):
            self.assertEqual(response.status_code, 401)
        self.assertFalse((Path(temp_dir) / "import_uploads").exists())

    def test_authorized_sync_uses_the_request_database_without_reinitializing_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(client, slug="owner", email="owner@example.test")
            engine = get_engine(os.environ["DATABASE_URL"])
            sessions = sessionmaker(bind=engine)
            with sessions() as session:
                owner = UserRepository(session).require_user_by_slug("owner")
                owner.spotify_sync_enabled = True
                connect_spotify_fixture(
                    session, user_id=owner.id, refresh_token="token", spotify_user_id="provider"
                )
            with patch(
                "backend.app.job_database.initialize_database",
                side_effect=AssertionError("unexpected schema setup"),
            ), patch(
                "backend.app.services.tracking.spotify.create_user_spotify_client"
            ) as spotify:
                spotify.return_value.account_id.return_value = "provider"
                spotify.return_value.fetch_recent_plays.return_value = []
                response = client.post("/api/users/owner/spotify/sync", headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {
                "tracks_fetched": 0, "accepted_plays": 0, "duplicate_plays": 0, "pending_batch_count": 0,
            })
            with sessions() as session:
                owner = UserRepository(session).require_user_by_slug("owner")
                credentials = SpotifyCredentialsRepository(session).get_for_user(owner.id)
                self.assertIsNotNone(credentials.last_successful_sync_at)
            engine.dispose()

    def test_manual_spotify_sync_rejects_non_owner_and_stale_owner_run(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(client, slug="owner", email="owner@example.test")
            outsider_headers = self._create_profile(client, slug="other", email="other@example.test")
            engine = get_engine(os.environ["DATABASE_URL"])
            self.addCleanup(engine.dispose)
            sessions = sessionmaker(bind=engine)
            with sessions() as session:
                owner = UserRepository(session).require_user_by_slug("owner")
                owner_id = owner.id
                owner.spotify_sync_enabled = True
                connect_spotify_fixture(
                    session, user_id=owner_id, refresh_token="original", spotify_user_id="provider",
                )

            def replace_during_fetch():
                with sessions() as session:
                    connect_spotify_fixture(
                        session, user_id=owner_id, refresh_token="replacement", spotify_user_id="provider",
                    )
                return []

            with patch("backend.app.services.tracking.spotify.create_user_spotify_client") as spotify:
                spotify.return_value.account_id.return_value = "provider"
                spotify.return_value.fetch_recent_plays.side_effect = replace_during_fetch
                endpoint = "/api/users/owner/spotify/sync"
                self.assertEqual(client.post(endpoint, headers=outsider_headers).status_code, 403)
                spotify.assert_not_called()
                response = client.post(endpoint, headers=headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json(), {"detail": "Spotify sync state changed. Please try again."})
            with sessions() as session:
                credentials = SpotifyCredentialsRepository(session).get_for_user(owner_id)
                self.assertIsNone(credentials.last_successful_sync_at)
                self.assertIsNone(credentials.last_sync_error)

    def test_spotify_disconnect_authorizes_before_lock_and_rechecks_ownership_under_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(client, slug="owner", email="owner@example.test")
            outsider = self._create_profile(client, slug="other", email="other@example.test")
            engine = get_engine(os.environ["DATABASE_URL"])
            self.addCleanup(engine.dispose)
            sessions = sessionmaker(bind=engine)
            with sessions() as session:
                owner = UserRepository(session).require_user_by_slug("owner")
                user_id, account_id = owner.id, owner.owner_account_id
                connect_spotify_fixture(session, user_id=user_id, refresh_token="fixture")

            endpoint = "/api/users/owner/spotify"
            with patch.object(profiles, "begin_write") as begin_write:
                self.assertEqual(client.delete(endpoint).status_code, 401)
                self.assertEqual(client.delete(endpoint, headers=outsider).status_code, 403)
                self.assertEqual(client.delete("/api/users/missing/spotify", headers=headers).status_code, 404)
                begin_write.assert_not_called()

            listening_write = spotify_oauth_service.listening_write

            @contextmanager
            def revoke_before_lock(write_session):
                with sessions() as session:
                    auth.unbind_profile_owner(session, user_slug="owner")
                with listening_write(write_session):
                    yield

            with patch.object(spotify_oauth_service, "listening_write", side_effect=revoke_before_lock):
                response = client.delete(endpoint, headers=headers)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["detail"], "The profile or its owner changed. Please try again.")

            with sessions() as session:
                self.assertIsNotNone(SpotifyCredentialsRepository(session).get_for_user(user_id))
                UserRepository(session).require_user_by_slug("owner").owner_account_id = account_id
                session.commit()
            self.assertEqual(client.delete(endpoint, headers=headers).status_code, 204)
            with sessions() as session:
                self.assertIsNone(SpotifyCredentialsRepository(session).get_for_user(user_id))

    def test_ineligible_owner_cannot_start_or_run_spotify_sync(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(
                client, slug="owner", email="owner@example.com"
            )

            spotify_status = client.get("/api/users/owner/spotify/status", headers=headers)
            spotify_connect = client.post("/api/users/owner/spotify/connect", headers=headers)
            spotify_sync = client.post("/api/users/owner/spotify/sync", headers=headers)

        self.assertEqual(spotify_status.status_code, 200)
        self.assertEqual(
            spotify_status.json(),
            {
                "connected": False,
                "spotify_sync_eligible": False,
                "spotify_user_id": None,
                "connected_at": None,
                "last_successful_sync_at": None,
                "last_sync_error": None,
            },
        )
        self.assertEqual(spotify_connect.status_code, 403)
        self.assertEqual(spotify_sync.status_code, 403)

    def test_inactive_enabled_owner_can_view_status_and_disconnect_but_cannot_connect_or_sync(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(client, slug="owner", email="owner@example.test")
            sessions = client.app.state.session_factory
            with sessions() as session:
                owner = UserRepository(session).require_user_by_slug("owner")
                owner.is_active = False
                owner.spotify_sync_enabled = True
                connect_spotify_fixture(
                    session, user_id=owner.id, refresh_token="fixture-token", spotify_user_id="fixture-account",
                )

            endpoint = "/api/users/owner/spotify"
            connected = client.get(f"{endpoint}/status", headers=headers)
            self.assertEqual(connected.status_code, 200)
            self.assertTrue(connected.json()["connected"])
            self.assertFalse(connected.json()["spotify_sync_eligible"])
            self.assertEqual(connected.json()["spotify_user_id"], "fixture-account")
            with patch.object(spotify_oauth_service, "create_spotify_oauth") as oauth, patch(
                "backend.app.services.tracking.spotify.create_user_spotify_client",
            ) as spotify:
                connect = client.post(f"{endpoint}/connect", headers=headers)
                sync = client.post(f"{endpoint}/sync", headers=headers)
            self.assertEqual(connect.status_code, 403)
            self.assertEqual(sync.status_code, 403)
            self.assertEqual(connect.json(), sync.json())
            oauth.assert_not_called()
            spotify.assert_not_called()
            with sessions() as session:
                self.assertIsNone(session.scalar(select(SpotifyOAuthState)))

            self.assertEqual(client.delete(endpoint, headers=headers).status_code, 204)
            disconnected = client.get(f"{endpoint}/status", headers=headers)
            self.assertEqual(disconnected.status_code, 200)
            self.assertFalse(disconnected.json()["connected"])
            self.assertFalse(disconnected.json()["spotify_sync_eligible"])

    def test_owner_cannot_mutate_albums_outside_profile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            alice_headers = self._create_profile(
                client, slug="alice", email="alice@example.com"
            )
            bob_headers = self._create_profile(
                client, slug="bob", email="bob@example.com"
            )
            alice_album_id = self._create_album(
                client,
                slug="alice",
                headers=alice_headers,
                artist="Alice Artist",
                name="Alice Album",
            )
            bob_album_id = self._create_album(
                client,
                slug="bob",
                headers=bob_headers,
                artist="Bob Artist",
                name="Bob Album",
            )

            refresh_response = client.post(
                f"/api/users/alice/albums/{bob_album_id}/refresh-metadata",
                headers=alice_headers,
            )
            update_response = client.patch(
                f"/api/users/alice/albums/{bob_album_id}",
                json={"name": "Changed by Alice"},
                headers=alice_headers,
            )
            merge_response = client.post(
                f"/api/users/alice/albums/{alice_album_id}/merge",
                json={"target_album_id": bob_album_id},
                headers=alice_headers,
            )
            delete_response = client.delete(
                f"/api/users/alice/albums/{bob_album_id}", headers=alice_headers
            )
            bob_state = client.get("/api/users/bob/album-state", headers=bob_headers).json()

        for response in (refresh_response, update_response, delete_response):
            self.assertEqual(response.status_code, 404)
        self.assertEqual(merge_response.status_code, 409)
        self.assertIn(str(bob_album_id), bob_state["completed_albums"])

    def test_delete_is_profile_scoped_and_merge_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            alice_headers = self._create_profile(
                client, slug="alice", email="alice@example.com"
            )
            bob_headers = self._create_profile(
                client, slug="bob", email="bob@example.com"
            )

            shared_id = self._create_album(
                client,
                slug="alice",
                headers=alice_headers,
                artist="Shared Artist",
                name="Shared Album",
            )
            self._create_album(
                client,
                slug="bob",
                headers=bob_headers,
                artist="Shared Artist",
                name="Shared Album",
            )
            source_id = self._create_album(
                client,
                slug="alice",
                headers=alice_headers,
                artist="Duplicate Artist",
                name="Source Album",
            )
            self._create_album(
                client,
                slug="bob",
                headers=bob_headers,
                artist="Duplicate Artist",
                name="Source Album",
            )
            target_id = self._create_album(
                client,
                slug="alice",
                headers=alice_headers,
                artist="Duplicate Artist",
                name="Target Album",
            )

            delete_response = client.delete(
                f"/api/users/alice/albums/{shared_id}", headers=alice_headers
            )
            merge_response = client.post(
                f"/api/users/alice/albums/{source_id}/merge",
                json={"target_album_id": target_id},
                headers=alice_headers,
            )
            alice_state = client.get("/api/users/alice/album-state", headers=alice_headers).json()
            bob_state = client.get("/api/users/bob/album-state", headers=bob_headers).json()

        self.assertEqual(delete_response.status_code, 204)
        self.assertEqual(merge_response.status_code, 409)
        self.assertNotIn(str(shared_id), alice_state["completed_albums"])
        self.assertIn("Shared Artist - Shared Album", {a["album_key"] for a in bob_state["completed_albums"].values()})
        self.assertIn(
            "Duplicate Artist - Source Album", {a["album_key"] for a in alice_state["completed_albums"].values()}
        )
        self.assertIn(
            "Duplicate Artist - Source Album", {a["album_key"] for a in bob_state["completed_albums"].values()}
        )

    def test_delete_and_rejected_merge_preserve_catalog_and_credit_facts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            headers = self._create_profile(
                client, slug="owner", email="owner@example.com"
            )
            delete_id = self._create_album(
                client,
                slug="owner",
                headers=headers,
                artist="Delete Artist",
                name="Delete Album",
            )
            source_id = self._create_album(
                client,
                slug="owner",
                headers=headers,
                artist="Merge Artist",
                name="Source Album",
            )
            target_id = self._create_album(
                client,
                slug="owner",
                headers=headers,
                artist="Merge Artist",
                name="Target Album",
            )
            self._add_credit_fact(temp_dir, delete_id, person_key="delete-producer")
            self._add_credit_fact(temp_dir, source_id, person_key="source-producer")

            delete_response = client.delete(
                f"/api/users/owner/albums/{delete_id}", headers=headers
            )
            merge_response = client.post(
                f"/api/users/owner/albums/{source_id}/merge",
                json={"target_album_id": target_id},
                headers=headers,
            )
            deleted_state = self._album_and_fact_exist(temp_dir, delete_id)
            merged_state = self._album_and_fact_exist(temp_dir, source_id)

        self.assertEqual(delete_response.status_code, 204)
        self.assertEqual(merge_response.status_code, 409)
        self.assertEqual(deleted_state, (True, True))
        self.assertEqual(merged_state, (True, True))
