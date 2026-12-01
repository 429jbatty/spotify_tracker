import tempfile
import unittest
from pathlib import Path
from threading import BoundedSemaphore, Event
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import connect_spotify_fixture, create_schema, ensure_test_profile, seed_album_state
from tests.google_account_fixture import create_google_account, stage_google_session
from backend.app.main import create_app
from backend.app.database.models import Album
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.library import manual


def sample_album_state():
    return {
        "last_checked": None,
        "albums_in_progress": {},
        "completed_albums": {
            "Artist - Old Title": {
                "artist": "Artist",
                "name": "Old Title",
                "release_year": 1999,
                "source": "musicbrainz",
                "listen_history": ["2026-04-01T10:00:00.000Z"],
            }
        },
        "most_recently_listened": ["Artist - Old Title"],
    }


class ApiAlbumActionTests(unittest.TestCase):
    def _client(self, temp_dir, state=None):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

        with session_factory() as session:
            repository = AlbumStateRepository(session, ensure_test_profile(session, slug="sample-profile"))
            seed_album_state(session, repository.user, state or sample_album_state())
            album = next(iter(repository.load()["completed_albums"].values()))
            account = create_google_account(session, email="owner@example.com")
            repository.user.owner_account_id = account.id
            token = stage_google_session(session, account=account)
            session.commit()

        env = {
            "DATABASE_URL": database_url,
            "MEDIA_DIR": temp_dir,
        }
        patcher = patch.dict("os.environ", env)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = TestClient(create_app())
        client.headers.update({"Authorization": f"Bearer {token}"})
        return client, album["id"], database_url

    def test_album_mutation_uses_one_owner_authorized_session(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)
            sessions = client.app.state.session_factory
            with sessions() as session:
                account = create_google_account(session, email="other@example.test")
                other_token = stage_google_session(session, account=account)
                session.commit()

            path = f"/api/users/sample-profile/albums/{album_id}/listens"
            denied = client.post(
                path,
                headers={"Authorization": f"Bearer {other_token}"},
                json={"listened_at": "2026-04-02T10:00:00.000Z"},
            )
            self.assertEqual(denied.status_code, 403)

            with patch.object(client.app.state, "session_factory", wraps=sessions) as factory:
                response = client.post(
                    path, json={"listened_at": "2026-04-03T10:00:00.000Z"},
                )
                factory.assert_called_once_with()

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["listen_history"],
                ["2026-04-01T10:00:00.000Z", "2026-04-03T10:00:00.000Z"],
            )

    def test_refresh_one_album_updates_metadata_and_preserves_listens(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.lookup.get_album_metadata",
                return_value={
                    "artist": "Artist",
                    "name": "Canonical Title",
                    "release_year": 2001,
                    "source": "musicbrainz",
                },
            ):
                response = client.post(f"/api/users/sample-profile/albums/{album_id}/refresh-metadata")

            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual(payload["name"], "Canonical Title")
            self.assertEqual(payload["release_year"], 2001)
            self.assertEqual(payload["listen_history"], ["2026-04-01T10:00:00.000Z"])

    def test_scoped_refresh_merges_against_catalog_updates_during_remote_lookup(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            state = sample_album_state()
            state["completed_albums"]["Artist - Old Title"]["_manual_input_identity"] = "original"
            client, album_id, _ = self._client(temp_dir, state)
            sessions = client.app.state.session_factory

            def update_identity_during_lookup(*_args, **_kwargs):
                with sessions() as other_session:
                    album = other_session.get(Album, album_id)
                    album.label = "Concurrent label"
                    album.metadata_json = {
                        **album.metadata_json, "_manual_input_identity": "concurrent", "genres": ["Jazz"],
                    }
                    other_session.commit()
                return {
                    "artist": "Artist", "name": "Old Title", "release_year": 2001, "label": None,
                    "source": "musicbrainz",
                }

            with patch(
                "backend.app.services.metadata.lookup.get_album_metadata",
                side_effect=update_identity_during_lookup,
            ):
                response = client.post(f"/api/users/sample-profile/albums/{album_id}/refresh-metadata")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["release_year"], 2001)
            with sessions() as session:
                album = session.get(Album, album_id)
                self.assertEqual(album.metadata_json["_manual_input_identity"], "concurrent")
                self.assertEqual(album.metadata_json["genres"], ["Jazz"])
                self.assertEqual(album.label, "Concurrent label")

    def test_failed_refresh_does_not_partially_update_album(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.lookup.get_album_metadata",
                side_effect=LookupError("No metadata returned."),
            ):
                response = client.post(f"/api/users/sample-profile/albums/{album_id}/refresh-metadata")

            state = client.get("/api/users/sample-profile/album-state").json()
            album = state["completed_albums"]["Artist - Old Title"]

        self.assertEqual(response.status_code, 502)
        self.assertEqual(album["release_year"], 1999)
        self.assertEqual(album["listen_history"], ["2026-04-01T10:00:00.000Z"])

    def test_manual_album_creation_validates_required_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            response = client.post("/api/users/sample-profile/albums", json={"artist": "Artist"})

        self.assertEqual(response.status_code, 422)

    def test_manual_album_creation_adds_album_and_initial_listen(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={
                        "artist": "New Artist",
                        "name": "New Album",
                        "listen_date": "2026-04-02T10:00:00.000Z",
                    },
                )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["artist"], "New Artist")
        self.assertEqual(payload["name"], "New Album")
        self.assertEqual(payload["listen_history"], ["2026-04-02T10:00:00.000Z"])
        self.assertEqual(payload["source"], "manual")
        self.assertEqual(payload["entry_source"], "manual")

    def test_manual_album_creation_without_listen_date_creates_album_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={"artist": "New Artist", "name": "No Listen Album"},
                )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["artist"], "New Artist")
        self.assertEqual(payload["name"], "No Listen Album")
        self.assertEqual(payload["listen_history"], [])

    def test_manual_album_creation_uses_high_confidence_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={
                    "artist": "Canonical Artist",
                    "name": "Canonical Album",
                    "release_year": 2026,
                    "release_group_mbid": "release-group-1",
                    "source": "musicbrainz",
                    "_musicbrainz_match": {"confidence": 91},
                },
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={"artist": "Input Artist", "name": "Input Album"},
                )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["artist"], "Canonical Artist")
        self.assertEqual(payload["name"], "Canonical Album")
        self.assertEqual(payload["release_year"], 2026)
        self.assertEqual(payload["release_group_mbid"], "release-group-1")
        self.assertEqual(payload["source"], "musicbrainz")
        self.assertEqual(payload["entry_source"], "manual")

    def test_manual_album_creation_falls_back_for_low_confidence_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={
                    "artist": "Wrong Artist",
                    "name": "Wrong Album",
                    "source": "musicbrainz",
                    "_musicbrainz_match": {"confidence": 60},
                },
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={"artist": "Input Artist", "name": "Input Album"},
                )

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["artist"], "Input Artist")
        self.assertEqual(payload["name"], "Input Album")
        self.assertEqual(payload["source"], "manual")
        self.assertEqual(payload["entry_source"], "manual")

    def test_manual_album_creation_persists_when_metadata_lookup_times_out(self):
        slots = BoundedSemaphore(1)
        finish_lookup = Event()

        def slow_metadata_lookup(*_args, **_kwargs):
            if not finish_lookup.wait(timeout=5):
                raise RuntimeError("Test did not release the lookup")
            return {
                "artist": "Canonical Artist", "name": "Canonical Album", "source": "musicbrainz",
                "_musicbrainz_match": {"confidence": 100},
            }

        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            with (
                patch.object(manual, "_metadata_slots", slots),
                patch.object(manual, "MANUAL_METADATA_TIMEOUT_SECONDS", 0.01),
                patch(
                    "backend.app.services.metadata.entrypoints.get_album_metadata",
                    side_effect=slow_metadata_lookup,
                ),
            ):
                try:
                    response = client.post(
                        "/api/users/sample-profile/albums",
                        json={"artist": "New Artist", "name": "New Album"},
                    )
                    self.assertFalse(slots.acquire(blocking=False))
                finally:
                    finish_lookup.set()
                    self.assertTrue(slots.acquire(timeout=5))

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload["artist"], "New Artist")
        self.assertEqual(payload["name"], "New Album")
        self.assertEqual(payload["source"], "manual")

    def test_manual_album_creation_persists_when_metadata_lookup_fails(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                side_effect=OSError("MusicBrainz is unavailable"),
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={"artist": "New Artist", "name": "New Album"},
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["source"], "manual")

    def test_repeated_manual_submission_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            payload = {
                "artist": "New Artist",
                "name": "New Album",
                "listen_date": "2026-04-02T10:00:00.000Z",
            }

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                first_response = client.post("/api/users/sample-profile/albums", json=payload)
                retry_response = client.post("/api/users/sample-profile/albums", json=payload)

            state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(retry_response.status_code, 201)
        self.assertEqual(first_response.json()["id"], retry_response.json()["id"])
        album = state["completed_albums"]["New Artist - New Album"]
        self.assertEqual(album["listen_history"], [payload["listen_date"]])

    def test_repeated_submission_reuses_manual_album_after_metadata_recovers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            payload = {
                "artist": "Input Artist",
                "name": "Input Album",
                "listen_date": "2026-04-02T10:00:00.000Z",
            }
            metadata = {
                "artist": "Canonical Artist",
                "name": "Canonical Album",
                "source": "musicbrainz",
                "_musicbrainz_match": {"confidence": 100},
            }

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                side_effect=[{}, metadata],
            ):
                first_response = client.post("/api/users/sample-profile/albums", json=payload)
                retry_response = client.post("/api/users/sample-profile/albums", json=payload)

            state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(retry_response.status_code, 201)
        self.assertEqual(first_response.json()["id"], retry_response.json()["id"])
        self.assertIn("Input Artist - Input Album", state["completed_albums"])
        self.assertNotIn("Canonical Artist - Canonical Album", state["completed_albums"])

    def test_retry_reuses_manual_album_after_metadata_refresh_renames_it(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            payload = {
                "artist": "Input Artist",
                "name": "Input Album",
                "listen_date": "2026-04-02T10:00:00.000Z",
            }
            canonical_metadata = {
                "artist": "Canonical Artist",
                "name": "Canonical Album",
                "source": "musicbrainz",
                "_musicbrainz_match": {"confidence": 100},
            }

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                created = client.post("/api/users/sample-profile/albums", json=payload)

            with patch(
                "backend.app.services.metadata.lookup.get_album_metadata",
                return_value=canonical_metadata,
            ):
                refreshed = client.post(
                    f"/api/users/sample-profile/albums/{created.json()['id']}/refresh-metadata"
                )

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                retried = client.post("/api/users/sample-profile/albums", json=payload)

            state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(created.status_code, 201)
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(retried.status_code, 201)
        self.assertEqual(created.json()["id"], retried.json()["id"])
        self.assertIn("Canonical Artist - Canonical Album", state["completed_albums"])
        self.assertNotIn("Input Artist - Input Album", state["completed_albums"])

    def test_manual_creation_skips_metadata_when_workers_are_busy(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            with (
                patch(
                    "backend.app.services.library.manual._metadata_slots.acquire",
                    return_value=False,
                ),
                patch(
                    "backend.app.services.metadata.entrypoints.get_album_metadata",
                ) as get_metadata,
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={"artist": "New Artist", "name": "New Album"},
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["source"], "manual")
        get_metadata.assert_not_called()

    def test_manual_creation_saves_the_listen_when_metadata_submission_is_rejected(self):
        slots = BoundedSemaphore(2)
        listened_at = "2026-04-02T10:00:00.000Z"
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)
            with (
                patch.object(manual, "_metadata_slots", slots),
                patch.object(manual._metadata_executor, "submit", side_effect=RuntimeError("shutdown")),
                patch("backend.app.services.metadata.entrypoints.get_album_metadata") as lookup,
            ):
                response = client.post("/api/users/sample-profile/albums", json={
                    "artist": "New Artist", "name": "New Album", "listen_date": listened_at,
                    "source": "user-input", "entry_source": "user-input",
                })

        self.assertEqual(response.status_code, 201, response.text)
        payload = response.json()
        self.assertEqual((payload["source"], payload["entry_source"]), ("manual", "manual"))
        self.assertEqual(payload["listen_history"], [listened_at])
        lookup.assert_not_called()
        self.assertTrue(slots.acquire(blocking=False))
        self.assertTrue(slots.acquire(blocking=False))

    def test_manual_creation_reuses_existing_canonical_album(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            with patch(
                "backend.app.services.metadata.entrypoints.get_album_metadata",
                return_value={},
            ):
                response = client.post(
                    "/api/users/sample-profile/albums",
                    json={
                        "artist": "Artist",
                        "name": "Old Title",
                        "listen_date": "2026-04-02T10:00:00.000Z",
                    },
                )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["name"], "Old Title")

    def test_metadata_edit_updates_only_supplied_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.patch(
                f"/api/users/sample-profile/albums/{album_id}",
                json={"label": "New Label"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["artist"], "Artist")
        self.assertEqual(payload["name"], "Old Title")
        self.assertEqual(payload["release_year"], 1999)
        self.assertEqual(payload["label"], "New Label")
        self.assertEqual(payload["listen_history"], ["2026-04-01T10:00:00.000Z"])

    def test_metadata_edit_and_refresh_keep_the_key_of_a_spotify_created_edition(self):
        state = sample_album_state()
        state["completed_albums"]["Artist - Old Title"]["release_group_mbid"] = "first-group"
        listened_at = "2026-04-02T10:00:00.000Z"
        edition_key = "Artist - Old Title [second-g]"
        metadata = {
            "artist": "Artist", "name": "Old Title", "release_group_mbid": "second-group",
            "image_url": "https://example.test/art.jpg", "source": "musicbrainz",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            client, first_id, _ = self._client(temp_dir, state=state)
            sessions = client.app.state.session_factory
            with sessions() as session:
                user = UserRepository(session).require_user_by_slug("sample-profile")
                user.spotify_sync_enabled = True
                connect_spotify_fixture(
                    session, user_id=user.id, refresh_token="fixture-token", spotify_user_id="fixture-account",
                )
            with patch(
                "backend.app.services.spotify_tracking.workflow.create_user_spotify_client",
            ) as spotify, patch("backend.app.services.metadata.entrypoints.get_album_metadata", return_value=metadata):
                spotify.return_value.fetch_recent_tracks.return_value = [{
                    "album_id": "edition", "album_name": "Old Title (Edition)", "artist": "Artist",
                    "track_spid": "track", "played_at": listened_at,
                }]
                spotify.return_value.fetch_album_facts.return_value = {"album_type": "album", "total_tracks": 1}
                sync = client.post("/api/users/sample-profile/spotify/sync")
            self.assertEqual(sync.status_code, 200, sync.text)
            records = client.get("/api/users/sample-profile/album-state").json()["completed_albums"]
            edition_id = records[edition_key]["id"]
            self.assertNotEqual(edition_id, first_id)

            edited = client.patch(f"/api/users/sample-profile/albums/{edition_id}", json={"label": "Edited Label"})
            self.assertEqual(edited.status_code, 200, edited.text)
            self.assertEqual(edited.json()["album_key"], edition_key)
            self.assertEqual(edited.json()["label"], "Edited Label")

            with patch("backend.app.services.metadata.lookup.get_album_metadata", return_value={**metadata, "label": "Refreshed Label"}):
                refreshed = client.post(f"/api/users/sample-profile/albums/{edition_id}/refresh-metadata")
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(refreshed.json()["album_key"], edition_key)
            records = client.get("/api/users/sample-profile/album-state").json()["completed_albums"]
            self.assertEqual(records["Artist - Old Title"]["listen_history"], ["2026-04-01T10:00:00.000Z"])
            edition = records[edition_key]
            self.assertEqual(edition["listen_history"], [listened_at])
            self.assertEqual(edition["image_url"], metadata["image_url"])
            self.assertEqual(edition["label"], "Refreshed Label")
            self.assertEqual(edition["release_group_mbid"], "second-group")

    def test_metadata_edit_duplicate_key_returns_merge_candidate(self):
        state = sample_album_state()
        state["completed_albums"] = {
            "The Jimi Hendrix Experience - Electric Ladyland": {
                "artist": "The Jimi Hendrix Experience",
                "name": "Electric Ladyland",
                "source": "musicbrainz",
                "listen_history": ["2026-03-01T10:00:00.000Z"],
            },
            "Jimi Hendrix - Electric Ladyland": {
                "artist": "Jimi Hendrix",
                "name": "Electric Ladyland",
                "source": "unknown",
                "listen_history": ["2026-04-18T23:36:49.796Z"],
            },
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir, state=state)
            initial_state = client.get("/api/users/sample-profile/album-state").json()
            duplicate_id = initial_state["completed_albums"][
                "Jimi Hendrix - Electric Ladyland"
            ]["id"]

            response = client.patch(
                f"/api/users/sample-profile/albums/{duplicate_id}",
                json={"artist": "The Jimi Hendrix Experience"},
            )

        self.assertEqual(response.status_code, 409)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "duplicate_album_key")
        self.assertEqual(
            detail["target_album"]["album_key"],
            "The Jimi Hendrix Experience - Electric Ladyland",
        )

    def test_merge_album_moves_listens_and_deletes_source(self):
        state = sample_album_state()
        state["completed_albums"] = {
            "The Jimi Hendrix Experience - Electric Ladyland": {
                "artist": "The Jimi Hendrix Experience",
                "name": "Electric Ladyland",
                "source": "musicbrainz",
                "listen_history": ["2026-03-01T10:00:00.000Z"],
            },
            "Jimi Hendrix - Electric Ladyland": {
                "artist": "Jimi Hendrix",
                "name": "Electric Ladyland",
                "source": "unknown",
                "listen_history": ["2026-04-18T23:36:49.796Z"],
            },
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir, state=state)
            initial_state = client.get("/api/users/sample-profile/album-state").json()
            duplicate_id = initial_state["completed_albums"][
                "Jimi Hendrix - Electric Ladyland"
            ]["id"]
            canonical_id = initial_state["completed_albums"][
                "The Jimi Hendrix Experience - Electric Ladyland"
            ]["id"]

            response = client.post(
                f"/api/users/sample-profile/albums/{duplicate_id}/merge",
                json={"target_album_id": canonical_id},
            )
            refreshed_state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["id"], canonical_id)
        self.assertEqual(
            payload["listen_history"],
            ["2026-03-01T10:00:00.000Z", "2026-04-18T23:36:49.796Z"],
        )
        self.assertNotIn(
            "Jimi Hendrix - Electric Ladyland",
            refreshed_state["completed_albums"],
        )

    def test_add_album_listen_appends_without_duplicate_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.post(
                f"/api/users/sample-profile/albums/{album_id}/listens",
                json={"listened_at": "2026-04-02T10:00:00.000Z"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["listen_history"],
            ["2026-04-01T10:00:00.000Z", "2026-04-02T10:00:00.000Z"],
        )

    def test_update_album_user_tags_replaces_tag_selection(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.put(
                f"/api/users/sample-profile/albums/{album_id}/your-tags",
                json={"your_tags": ["atmospheric", "cohesive"]},
            )

            refreshed_state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["your_tags"], ["atmospheric", "cohesive"])
        self.assertEqual(
            refreshed_state["completed_albums"]["Artist - Old Title"]["your_tags"],
            ["atmospheric", "cohesive"],
        )

    def test_update_album_user_tags_rejects_unknown_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.put(
                f"/api/users/sample-profile/albums/{album_id}/your-tags",
                json={"your_tags": ["made-up-tag"]},
            )

        self.assertEqual(response.status_code, 422)

    def test_update_album_user_feedback_replaces_rating_and_notes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.put(
                f"/api/users/sample-profile/albums/{album_id}/your-feedback",
                json={"rating": 7, "notes": "Strong opener, weaker middle."},
            )

            refreshed_state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rating"], 7)
        self.assertEqual(response.json()["notes"], "Strong opener, weaker middle.")
        self.assertEqual(
            refreshed_state["completed_albums"]["Artist - Old Title"]["rating"],
            7,
        )
        self.assertEqual(
            refreshed_state["completed_albums"]["Artist - Old Title"]["notes"],
            "Strong opener, weaker middle.",
        )

    def test_delete_album_listen_removes_only_that_listen(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)
            client.post(
                f"/api/users/sample-profile/albums/{album_id}/listens",
                json={"listened_at": "2026-04-02T10:00:00.000Z"},
            )

            response = client.request(
                "DELETE",
                f"/api/users/sample-profile/albums/{album_id}/listens",
                json={"listened_at": "2026-04-01T10:00:00.000Z"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["listen_history"], ["2026-04-02T10:00:00.000Z"])

    def test_delete_missing_album_listen_returns_not_found(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.request(
                "DELETE",
                f"/api/users/sample-profile/albums/{album_id}/listens",
                json={"listened_at": "2026-04-03T10:00:00.000Z"},
            )

        self.assertEqual(response.status_code, 404)

    def test_refresh_duplicate_album_merges_only_the_selected_profile(self):
        state = sample_album_state()
        state["completed_albums"] = {
            "The Jimi Hendrix Experience - Electric Ladyland": {
                "artist": "The Jimi Hendrix Experience",
                "name": "Electric Ladyland",
                "release_group_mbid": "canonical-release-group",
                "source": "musicbrainz",
                "label": "Target label",
                "local_image_path": "artwork/target.jpg",
                "listen_history": ["2026-03-01T10:00:00.000Z"],
            },
            "Jimi Hendrix - Electric Ladyland": {
                "artist": "Jimi Hendrix",
                "name": "Electric Ladyland",
                "source": "unknown",
                "label": "Source label",
                "local_image_path": "artwork/source.jpg",
                "listen_history": ["2026-04-18T23:36:49.796Z"],
            },
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir, state=state)
            initial_state = client.get("/api/users/sample-profile/album-state").json()
            duplicate_id = initial_state["completed_albums"][
                "Jimi Hendrix - Electric Ladyland"
            ]["id"]
            canonical_id = initial_state["completed_albums"][
                "The Jimi Hendrix Experience - Electric Ladyland"
            ]["id"]

            with client.app.state.session_factory() as session:
                other = UserRepository(session).stage_user(slug="other", display_name="Other")
                library = AlbumLibrary(session, other)
                library.add_listen(duplicate_id, "2026-04-20T00:00:00.000Z")
                library.add_listen(canonical_id, "2026-04-21T00:00:00.000Z")

            with patch(
                "backend.app.services.metadata.lookup.get_album_metadata",
                return_value={
                    "artist": "The Jimi Hendrix Experience",
                    "name": "Electric Ladyland",
                    "release_group_mbid": "canonical-release-group",
                    "release_year": 1968,
                    "source": "musicbrainz",
                },
            ):
                response = client.post(f"/api/users/sample-profile/albums/{duplicate_id}/refresh-metadata")

            refreshed_state = client.get("/api/users/sample-profile/album-state").json()
            other_state = client.get("/api/users/other/album-state").json()["completed_albums"]

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["id"], canonical_id)
        self.assertEqual(payload["artist"], "The Jimi Hendrix Experience")
        self.assertEqual(payload["name"], "Electric Ladyland")
        self.assertEqual(payload["release_year"], 1968)
        self.assertEqual(payload["label"], "Source label")
        self.assertEqual(payload["image_url"], "/media/artwork/source.jpg")
        self.assertEqual(
            payload["listen_history"],
            ["2026-03-01T10:00:00.000Z", "2026-04-18T23:36:49.796Z"],
        )
        self.assertIn(
            "The Jimi Hendrix Experience - Electric Ladyland",
            refreshed_state["completed_albums"],
        )
        self.assertNotIn(
            "Jimi Hendrix - Electric Ladyland",
            refreshed_state["completed_albums"],
        )

        source = other_state["Jimi Hendrix - Electric Ladyland"]
        target = other_state["The Jimi Hendrix Experience - Electric Ladyland"]
        self.assertEqual(source["listen_history"], ["2026-04-20T00:00:00.000Z"])
        self.assertEqual(target["listen_history"], ["2026-04-21T00:00:00.000Z"])
        self.assertEqual(target["label"], "Source label")

    def test_delete_album_removes_album_and_listens(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, album_id, _ = self._client(temp_dir)

            response = client.delete(f"/api/users/sample-profile/albums/{album_id}")
            refreshed_state = client.get("/api/users/sample-profile/album-state").json()

        self.assertEqual(response.status_code, 204)
        self.assertEqual(refreshed_state["completed_albums"], {})
        self.assertEqual(refreshed_state["most_recently_listened"], [])

    def test_delete_missing_album_returns_not_found(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client, _, _ = self._client(temp_dir)

            response = client.delete("/api/users/sample-profile/albums/999999")

        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
