"""Use provider-boundary mutations to exercise authorization after slow work."""

import asyncio
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import UUID

import httpx
from sqlalchemy import func, select

from backend.app.database.models import Account, Album, AlbumListen, ImportedListeningEvent, ImportSession, User, UserAlbum
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.routers import imports
from backend.app.services.auth import entrypoints as auth
from backend.app.services.imports import lastfm, review, spotify_source
from backend.app.services.imports.lastfm_client import LastfmFetchResult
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

    def test_spotify_disconnect_refuses_replacement_with_the_same_id_slug_and_owner(self):
        begin_profile_write = auth.begin_profile_write

        def replace_before_write(session, profile):
            self.replace_listener()
            with self.sessions() as replacement_session:
                connect_spotify_fixture(replacement_session, user_id=self.listener_id, refresh_token="replacement")
            return begin_profile_write(session, profile)

        with patch.object(auth, "begin_profile_write", side_effect=replace_before_write):
            response = self.client.delete("/api/users/listener/spotify", headers=self.listener_headers)
        self.assertEqual(response.status_code, 409, response.text)
        with self.sessions() as session:
            credentials = SpotifyCredentialsRepository(session).get_for_user(self.listener_id)
            self.assertEqual(credentials.refresh_token, "replacement")

    def test_lastfm_preview_closes_read_session_and_rechecks_after_provider(self):
        def fetch(*args, **kwargs):
            self.assertEqual(self.open_request_sessions, 0)
            self.replace_listener()
            return LastfmFetchResult([], 0)

        with patch.object(lastfm, "fetch_lastfm_recent_tracks", side_effect=fetch) as provider:
            response = self.client.post("/api/users/listener/imports/preview", headers=self.listener_headers, json={
                "source": "lastfm", "lastfm_username": "listener",
            })
        provider.assert_called_once()
        self.assertEqual(response.status_code, 409, response.text)

    def test_zip_rechecks_owner_after_hashing_and_cleans_unclaimed_artifact(self):
        file_sha256 = spotify_source._file_sha256

        def hash_and_unbind(path):
            self.assertEqual(self.open_request_sessions, 0)
            checksum = file_sha256(path)
            self.unbind_listener()
            return checksum

        with patch.object(spotify_source, "_file_sha256", side_effect=hash_and_unbind), patch.object(
            imports, "_start_import_background_worker",
        ) as dispatch:
            response = self.client.post(
                "/api/users/listener/imports/spotify/upload", headers=self.listener_headers,
                files={"file": ("history.zip", b"fixture archive", "application/zip")},
            )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(list((self.directory / "data/import_uploads").iterdir()), [])
        dispatch.assert_not_called()
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(ImportSession)), 0)

    def test_cancelled_zip_request_keeps_queued_artifact_and_dispatches_worker(self):
        hashing = Event()
        resume_hash = Event()
        dispatched = Event()
        file_sha256 = spotify_source._file_sha256

        def pause_hash(path):
            checksum = file_sha256(path)
            hashing.set()
            if not resume_hash.wait(timeout=5):
                raise RuntimeError("Test did not release ZIP hashing")
            return checksum

        async def cancel_request():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://test",
            ) as client:
                request = asyncio.create_task(client.post(
                    "/api/users/listener/imports/spotify/upload", headers=self.listener_headers,
                    files={"file": ("history.zip", b"fixture archive", "application/zip")},
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(hashing.wait, 5))
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                finally:
                    resume_hash.set()
                self.assertTrue(await asyncio.to_thread(dispatched.wait, 5))

        def capture_dispatch(*args):
            dispatched.set()

        with (
            patch.object(spotify_source, "_file_sha256", side_effect=pause_hash),
            patch.object(imports, "_start_import_background_worker", side_effect=capture_dispatch) as dispatch,
        ):
            asyncio.run(cancel_request())

        with self.sessions() as session:
            queued = session.scalars(select(ImportSession)).one()
            self.assertEqual((queued.user_id, queued.status), (self.listener_id, "queued"))
            self.assertEqual(Path(queued.artifact_path).read_bytes(), b"fixture archive")
            dispatch.assert_called_once_with(queued.id, self.tracked_session)

    def test_accepted_import_runs_after_owner_changes(self):
        with patch.object(imports, "_start_import_background_worker") as dispatch:
            response = self.client.post("/api/users/listener/imports/commit", headers=self.listener_headers, json={
                "source": "lastfm", "lastfm_username": "listener",
            })
        self.assertEqual(response.status_code, 200, response.text)
        import_id = response.json()["import_session_id"]
        dispatch.assert_called_once_with(import_id, self.tracked_session)
        with self.sessions() as session:
            self.assertEqual(session.get(ImportSession, import_id).status, "queued")
            owner = session.scalar(select(Account).where(Account.email == "unowned@fixture.test"))
            session.get(User, self.listener_id).owner_account_id = owner.id
            session.commit()
        with patch.object(lastfm, "fetch_lastfm_recent_tracks", return_value=LastfmFetchResult([], 0)):
            imports._run_import_background_worker(import_id, self.tracked_session)
        response = self.client.get("/api/users/listener/imports", headers=self.account_headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()[0]["status"], "completed")

    def _stage_review(self, owner_id):
        with self.sessions() as session:
            row = ImportSession(
                user_id=owner_id, source="spotify_import", status="completed", started_at="2026-01-01",
            )
            session.add(row)
            session.flush()
            event = ImportedListeningEvent(
                user_id=owner_id, import_session_id=row.id, source="spotify_import", event_fingerprint="fixture",
                listened_at="2026-01-01", artist="Artist", album="Review", match_status="candidate_review",
            )
            session.add(event)
            session.commit()
            return row.id, event.id

    def test_owner_context_does_not_grant_access_to_another_profiles_imports(self):
        import_id, review_id = self._stage_review(self.outside_id)
        prefix = "/api/users/listener/imports"
        for method, url, kwargs in (
            ("GET", f"{prefix}/{import_id}/logs", {}),
            ("GET", f"{prefix}/{import_id}/diagnostics", {"params": {"artist": "Artist", "album": "Album"}}),
            ("POST", f"{prefix}/review/{review_id}/resolve", {"json": {"existing_album_id": 1}}),
            ("DELETE", f"{prefix}/{import_id}", {}),
        ):
            with self.subTest(url=url):
                result = self.client.request(method, url, headers=self.listener_headers, **kwargs)
                self.assertEqual(result.status_code, 404, result.text)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(ImportSession, import_id))
            self.assertEqual(session.get(ImportedListeningEvent, review_id).match_status, "candidate_review")

    def test_review_failure_rolls_back_album_and_event_changes_together(self):
        _, review_id = self._stage_review(self.listener_id)
        with patch.object(review.import_events, "record_candidate_result", side_effect=RuntimeError("failed review")):
            with self.assertRaisesRegex(RuntimeError, "failed review"):
                self.client.post(
                    f"/api/users/listener/imports/review/{review_id}/resolve",
                    headers=self.listener_headers, json={"create_album": {"artist": "Artist", "name": "Review", "listened_at": "2026-01-01"}},
                )
        with self.sessions() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(Album)), 0)
            self.assertEqual(session.get(ImportedListeningEvent, review_id).match_status, "candidate_review")
