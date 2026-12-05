"""Use provider-boundary mutations to exercise authorization after slow work."""

from unittest.mock import patch
from uuid import UUID

from sqlalchemy import select

from backend.app.database.models import Album, AlbumListen, User, UserAlbum
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.auth import entrypoints as auth
from backend.app.services.metadata import entrypoints as metadata_entrypoints
from backend.app.services.metadata import lookup as metadata_lookup
from tests.database_helpers import connect_spotify_fixture
from tests.authorization_fixture import AuthorizationFixture


class AuthorizationWriteBoundaryTests(AuthorizationFixture):
    def _create_album(self, name="Record"):
        with patch.object(metadata_entrypoints, "get_album_metadata", return_value={}):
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
            return {}

        with patch.object(metadata_entrypoints, "get_album_metadata", side_effect=lookup):
            response = self.client.post(
                "/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Artist", "name": "Record"},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get("/api/users/listener/export", headers=self.listener_headers).json()["completed_albums"], {})

    def test_manual_create_cannot_restore_a_membership_removed_during_metadata_lookup(self):
        album_id = self._create_album()
        with self.sessions() as session:
            AlbumLibrary(session, session.get(User, self.outside_id)).add_listen(album_id, "2026-01-01")

        def lookup(*args, **kwargs):
            with self.sessions() as session:
                AlbumLibrary(session, session.get(User, self.listener_id)).remove_album(album_id)
            return {}

        with patch.object(metadata_entrypoints, "get_album_metadata", side_effect=lookup):
            response = self.client.post(
                "/api/users/listener/albums", headers=self.listener_headers,
                json={"artist": "Artist", "name": "Record", "listen_date": "2026-01-02"},
            )
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            memberships = session.scalars(select(UserAlbum.user_id).where(UserAlbum.album_id == album_id)).all()
            self.assertEqual(memberships, [self.outside_id])

    def test_manual_create_cannot_restore_a_membership_identified_only_by_enrichment(self):
        album_id = self._create_album(name="Canonical Record")
        entered = {"artist": "Alias Artist", "name": "Entered Title", "listen_date": "2026-01-02"}
        prepared = {
            "artist": "Artist", "name": "Canonical Record", "source": "musicbrainz",
            "_musicbrainz_match": {"confidence": 100},
        }
        with self.sessions() as session:
            AlbumLibrary(session, session.get(User, self.outside_id)).add_listen(album_id, "2026-01-01")
            library = AlbumLibrary(session, session.get(User, self.listener_id))
            self.assertIsNone(library.find_album_to_add(entered))
            self.assertEqual(library.find_album_to_add(prepared).id, album_id)

        def lookup(artist, title, **kwargs):
            self.assertEqual((artist, title), (entered["artist"], entered["name"]))
            self.assertEqual(self.open_request_sessions, 0)
            with self.sessions() as session:
                AlbumLibrary(session, session.get(User, self.listener_id)).remove_album(album_id)
            return prepared

        with patch.object(metadata_entrypoints, "get_album_metadata", side_effect=lookup):
            response = self.client.post("/api/users/listener/albums", headers=self.listener_headers, json=entered)

        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            self.assertEqual(session.scalars(select(UserAlbum.user_id).where(UserAlbum.album_id == album_id)).all(), [
                self.outside_id,
            ])
            self.assertEqual(
                session.execute(select(AlbumListen.user_id, AlbumListen.listened_at).where(
                    AlbumListen.album_id == album_id,
                )).all(),
                [(self.outside_id, "2026-01-01")],
            )
            self.assertIsNone(AlbumLibrary(session, session.get(User, self.listener_id)).find_album_to_add(entered))

    def test_refresh_discards_old_result_if_owner_or_album_identity_changes(self):
        for operation in ("rename", "remove membership", "change owner"):
            with self.subTest(operation=operation):
                album_id = self._create_album(operation)
                if operation == "remove membership":
                    with self.sessions() as session:
                        AlbumLibrary(session, session.get(User, self.outside_id)).add_listen(album_id, "2026-01-01")

                def refresh(artist, title, **kwargs):
                    self.assertEqual(self.open_request_sessions, 0)
                    with self.sessions() as session:
                        library = AlbumLibrary(session, session.get(User, self.listener_id))
                        if operation == "rename":
                            library.patch_metadata(album_id, {"name": "New identity"})
                        elif operation == "remove membership":
                            library.remove_album(album_id)
                        elif operation == "change owner":
                            self.unbind_listener()
                    return {"artist": artist, "name": title, "label": "Old metadata result"}

                with patch.object(metadata_lookup, "get_album_metadata", side_effect=refresh):
                    response = self.client.post(
                        f"/api/users/listener/albums/{album_id}/refresh-metadata", headers=self.listener_headers,
                    )
                self.assertEqual(response.status_code, 409, response.text)
                with self.sessions() as session:
                    album = session.get(Album, album_id)
                    self.assertIsNone(album.label)
                    if operation == "rename":
                        self.assertEqual(album.name, "New identity")
                    elif operation == "remove membership":
                        users = session.scalars(select(UserAlbum.user_id).where(UserAlbum.album_id == album_id)).all()
                        self.assertEqual(users, [self.outside_id])

    def test_database_only_album_write_rechecks_authority_under_lock(self):
        album_id = self._create_album()
        begin_write = auth.begin_profile_write

        def revoke_before_write(session, profile):
            self.unbind_listener()
            return begin_write(session, profile)

        with patch.object(auth, "begin_profile_write", side_effect=revoke_before_write):
            response = self.client.put(
                f"/api/users/listener/albums/{album_id}/your-feedback", headers=self.listener_headers,
                json={"rating": 8},
            )
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            self.assertIsNone(session.scalar(select(UserAlbum.rating).where(UserAlbum.album_id == album_id)))
