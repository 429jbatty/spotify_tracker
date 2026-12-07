"""Use provider-boundary mutations to exercise authorization after slow work."""

from unittest.mock import patch
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import select

from backend.app.database.models.listening import ListeningAlbum, ListeningUserAlbum
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.plays import utc_us
from backend.app.services.library import entrypoints as library_actions
from backend.app.services.metadata import refresh as metadata_refresh
from tests.database_helpers import stage_shared_album
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.auth import entrypoints as auth
from tests.database_helpers import connect_spotify_fixture
from tests.authorization_fixture import AuthorizationFixture


class AuthorizationWriteBoundaryTests(AuthorizationFixture):
    def _create_album(self, name="Record"):
        with patch.object(library_actions, "prepare_manual_metadata", return_value=None):
            response = self.client.post(
                "/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Artist", "name": name},
            )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]

    def test_profile_creation_paths_keep_uuid_across_rename_rebind_and_reconnect(self):
        response = self.client.post("/api/users", headers=self.account_headers, json={
            "slug": "created-in-api", "display_name": "Created in API",
        })
        self.assertEqual(response.status_code, 201)
        with self.sessions() as session:
            users = UserRepository(session)
            profiles = {slug: users.require_user_by_slug(slug) for slug in ("sample-profile", "listener", "outside", "created-in-api")}
            original = {slug: user.profile_uuid for slug, user in profiles.items()}
            self.assertEqual(len(set(original.values())), 4)
            self.assertTrue(all(UUID(value).version == 4 for value in original.values()))
            self.assertEqual(users.require_user_by_slug("sample-profile").profile_uuid, original["sample-profile"])
            self.assertEqual(users.require_user_by_slug("listener").profile_uuid, original["listener"])
            profiles["listener"].slug = "renamed-listener"
            session.commit()
            connect_spotify_fixture(session, user_id=self.listener_id, refresh_token="fixture-1")
            connect_spotify_fixture(session, user_id=self.listener_id, refresh_token="fixture-2")
            auth.unbind_profile_owner(session, user_slug="renamed-listener")
            auth.bind_profile_owner(session, user_slug="renamed-listener", account_email="listener@fixture.test")
            self.assertEqual(users.require_user_by_slug("renamed-listener").profile_uuid, original["listener"])

    def test_manual_create_refuses_replacement_with_the_same_id_slug_and_owner(self):
        def lookup(*args, **kwargs):
            self.assertEqual(self.open_request_sessions, 0)
            self.replace_listener()
            return None

        with patch.object(library_actions, "prepare_manual_metadata", side_effect=lookup):
            response = self.client.post(
                "/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Artist", "name": "Record"},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get("/api/users/listener/export", headers=self.listener_headers).json()["completed_albums"], {})

    def test_manual_create_cannot_restore_a_membership_removed_during_metadata_lookup(self):
        album_id = self._create_album()
        def lookup(*args, **kwargs):
            with self.sessions() as session, listening_write(session):
                ListeningLibraryRepository(session, self.listener_id).remove_membership(album_id, now_us=utc_us())
            return None
        with patch.object(library_actions, "prepare_manual_metadata", side_effect=lookup):
            response = self.client.post("/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Artist", "name": "Record", "listen_date": "2026-01-02"})
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(ListeningUserAlbum.id).where(ListeningUserAlbum.album_id == album_id)))

    def test_manual_create_cannot_restore_a_membership_identified_only_by_enrichment(self):
        with self.sessions() as session, listening_write(session):
            album = stage_shared_album(session, artist="Artist", name="Canonical Record")
            session.flush()
            album_id, group_id = album.id, album.release_group_mbid
            for user_id in (self.listener_id, self.outside_id):
                ListeningLibraryRepository(session, user_id).ensure(album_id, now_us=utc_us(), origin={"kind": "manual"})
        def lookup(*args, **kwargs):
            with self.sessions() as session, listening_write(session):
                ListeningLibraryRepository(session, self.listener_id).remove_membership(album_id, now_us=utc_us())
            return {"id": group_id}, None, None, []
        with patch.object(library_actions, "prepare_manual_metadata", side_effect=lookup):
            response = self.client.post("/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Alias Artist", "name": "Entered Title", "listen_date": "2026-01-02"})
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(ListeningUserAlbum.user_id).where(ListeningUserAlbum.album_id == album_id)).all(), [self.outside_id])

    def test_refresh_discards_old_result_if_owner_or_album_identity_changes(self):
        for operation in ("rename", "remove membership", "change owner"):
            with self.subTest(operation=operation):
                with self.sessions() as session, listening_write(session):
                    album = stage_shared_album(session, artist="Artist", name=operation)
                    session.flush()
                    album_id, group_id = album.id, album.release_group_mbid
                    for user_id in (self.listener_id, self.outside_id):
                        ListeningLibraryRepository(session, user_id).ensure(album_id, now_us=utc_us(), origin={"kind": "manual"})
                def refresh(*args, **kwargs):
                    if operation == "change owner":
                        self.unbind_listener()
                    else:
                        with self.sessions() as session, listening_write(session):
                            if operation == "rename":
                                session.get(ListeningAlbum, album_id).name = "New identity"
                            else:
                                ListeningLibraryRepository(session, self.listener_id).remove_membership(album_id, now_us=utc_us())
                    return {"id": group_id, "title": operation, "artist-credit-phrase": "Artist"}, None, None, []
                with patch.object(metadata_refresh, "_replacement", side_effect=refresh):
                    response = self.client.post(f"/api/users/listener/albums/{album_id}/refresh-metadata", headers=self.listener_headers)
                self.assertEqual(response.status_code, 409, response.text)
                with self.sessions() as session:
                    album = session.get(ListeningAlbum, album_id)
                    self.assertIsNone(album.label)
                    if operation == "rename":
                        self.assertEqual(album.name, "New identity")
                    if operation == "remove membership":
                        users = session.scalars(select(ListeningUserAlbum.user_id).where(ListeningUserAlbum.album_id == album_id)).all()
                        self.assertEqual(users, [self.outside_id])

    def test_database_only_album_write_rechecks_authority_under_lock(self):
        album_id = self._create_album()
        listening_write = library_actions.listening_write
        @contextmanager
        def revoke_before_write(session):
            self.unbind_listener()
            with listening_write(session):
                yield
        with patch.object(library_actions, "listening_write", side_effect=revoke_before_write):
            response = self.client.put(f"/api/users/listener/albums/{album_id}/your-feedback", headers=self.listener_headers,
                                       json={"rating": 8})
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(ListeningUserAlbum.rating).where(ListeningUserAlbum.album_id == album_id)))
