"""Exercise album and listen identity, authorization and persistence through HTTP."""

import tempfile
from contextlib import ExitStack
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum
from backend.app.database.repositories.album_records import listen_time
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.main import create_app
from backend.app.services.listening.plays import utc_us
from tests.database_helpers import ensure_test_profile, fixture_mbid, stage_shared_album
from tests.google_account_fixture import create_google_account, stage_google_session


class ApiAlbumActionTests(unittest.TestCase):
    def setUp(self):
        self._contexts = ExitStack()
        self.addCleanup(self._contexts.close)
        directory = self._contexts.enter_context(tempfile.TemporaryDirectory())
        self._contexts.enter_context(patch.dict("os.environ", {"DATABASE_URL": f"sqlite:///{Path(directory) / 'tracker.sqlite'}",
                                                   "MEDIA_DIR": directory}))
        self.client = self._contexts.enter_context(TestClient(create_app()))
        self.sessions = self.client.app.state.session_factory
        self.base = "/api/users/listener"
        with self.sessions() as session:
            owner = create_google_account(session, email="owner@example.test")
            other = create_google_account(session, email="other@example.test")
            profile = ensure_test_profile(session, slug="listener")
            profile.owner_account_id = owner.id
            self.profile_id = profile.id
            self.owner = {"Authorization": f"Bearer {stage_google_session(session, account=owner)}"}
            self.other = {"Authorization": f"Bearer {stage_google_session(session, account=other)}"}
            session.commit()

    def create_private(self, name, **fields):
        with patch("backend.app.services.library.entrypoints.prepare_manual_metadata", return_value=None):
            response = self.client.post(f"{self.base}/albums", headers=self.owner,
                                        json={"artist": "Artist", "name": name, **fields})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def get_state(self, *, headers=None):
        response = self.client.get(f"{self.base}/album-state", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_owner_manually_creates_and_retries_one_listen(self):
        first = self.create_private("Unknown Album", listen_date="2023-08-17", release_year=1995)
        again = self.create_private("Unknown Album", listen_date="2023-08-17")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(again["release_year"], 1995)
        self.assertEqual([entry["listened_at"] for entry in again["listens"]], ["2023-08-17"])
        self.assertEqual(again["listens"][0]["source"], "manual")
        self.assertEqual(again["listens"][0]["origins"], ["manual"])
        self.assertNotIn("entry_source", again)
        self.assertNotIn("source", again)
        self.assertEqual(self.get_state(headers=self.owner)["most_recently_listened"], [str(first["id"])])

    def test_manual_submission_failure_releases_worker_slot_and_persists(self):
        from backend.app.services.library import manual

        with patch.object(manual._metadata_executor, "submit", side_effect=RuntimeError("executor is unavailable")):
            response = self.client.post(f"{self.base}/albums", headers=self.owner,
                                        json={"artist": "Artist", "name": "Fallback", "listen_date": "2025-01-01"})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()["listens"][0]["listened_at"], "2025-01-01")
        self.assertTrue(manual._metadata_slots.acquire(blocking=False))
        manual._metadata_slots.release()

    def test_private_album_is_owner_only_and_never_in_public_activity(self):
        album = self.create_private("Private Demo", listen_date="2025-01-01")
        self.assertIn(str(album["id"]), self.get_state(headers=self.owner)["completed_albums"])
        self.assertEqual(self.get_state()["completed_albums"], {})
        self.assertEqual(self.get_state(headers=self.other)["completed_albums"], {})
        public = self.client.get("/api/public/splash")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.json()["recent_activity"], [])
        connections = self.client.get(f"{self.base}/connections/recurring")
        self.assertNotIn("Private Demo", connections.text)
        self.assertEqual(self.client.get(f"{self.base}/export", headers=self.other).status_code, 403)

    def test_same_name_albums_persist_independently_in_state_export_and_actions(self):
        with self.sessions() as session, listening_write(session):
            catalog = [
                stage_shared_album(session, artist="Same Artist", name="Same Title", group_mbid=fixture_mbid(n))
                for n in ("first group", "second group")
            ]
            session.flush()
            ids = [album.id for album in catalog]
            library = ListeningLibraryRepository(session, self.profile_id)
            for album_id in ids:
                library.manual_listen(album_id, listened_at_us=listen_time("2024-04-01")[0], now_us=utc_us())
        for route in ("album-state", "export"):
            response = self.client.get(f"{self.base}/{route}", headers=self.owner)
            self.assertEqual(set(response.json()["completed_albums"]), set(map(str, ids)))
        first, second = ids
        result = self.client.put(f"{self.base}/albums/{first}/your-feedback", headers=self.owner,
                                 json={"rating": 9, "notes": " favorite "})
        self.assertEqual((result.json()["rating"], result.json()["notes"]), (9, "favorite"))
        result = self.client.put(f"{self.base}/albums/{first}/your-tags", headers=self.owner,
                                 json={"your_tags": ["lush", "lush"]})
        self.assertEqual(result.json()["your_tags"], ["lush"])
        self.assertEqual(self.get_state(headers=self.owner)["completed_albums"][str(second)]["your_tags"], [])
        self.assertEqual(self.client.delete(f"{self.base}/albums/{first}", headers=self.owner).status_code, 204)
        self.assertEqual(set(self.get_state(headers=self.owner)["completed_albums"]), {str(second)})

    def test_listens_on_same_date_edit_and_delete_by_id(self):
        album = self.create_private("Calendar", listen_date="2024-12-01")
        path = f'{self.base}/albums/{album["id"]}/listens'
        response = self.client.post(path, headers=self.owner, json={"listened_at": "2024-12-01"})
        first, second = response.json()["listens"]
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["listened_at"], second["listened_at"])
        denied = self.client.delete(f"{path}/{first['id']}", headers=self.other)
        self.assertEqual(denied.status_code, 403)
        changed = self.client.patch(f"{path}/{second['id']}", headers=self.owner, json={"listened_at": "2024-12-02"})
        self.assertEqual([row["listened_at"] for row in changed.json()["listens"]], ["2024-12-01", "2024-12-02"])
        deleted = self.client.delete(f"{path}/{first['id']}", headers=self.owner)
        self.assertEqual([row["id"] for row in deleted.json()["listens"]], [second["id"]])
        self.assertEqual(self.client.delete(f"{path}/{first['id']}", headers=self.owner).status_code, 404)

    def test_merge_and_colliding_private_edit_leave_history_untouched(self):
        first = self.create_private("First", listen_date="2025-01-01")
        second = self.create_private("Second", listen_date="2025-01-02")
        path = f'{self.base}/albums/{first["id"]}'
        before = self.get_state(headers=self.owner)
        merged = self.client.post(f"{path}/merge", headers=self.owner, json={"target_album_id": second["id"]})
        self.assertEqual(merged.status_code, 409)
        edited = self.client.patch(path, headers=self.owner, json={"name": "Second"})
        self.assertEqual(edited.status_code, 409)
        self.assertEqual(self.get_state(headers=self.owner), before)
        changed = self.client.patch(path, headers=self.owner, json={"name": "First Remastered", "release_year": 2001})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["listens"], first["listens"])

    def test_invalid_fields_do_not_mutate_membership(self):
        album = self.create_private("Input")
        path = f'{self.base}/albums/{album["id"]}'
        self.assertEqual(self.client.post(f"{path}/listens", headers=self.owner,
                                          json={"listened_at": "2025-01-01T00:00:00"}).status_code, 422)
        self.assertEqual(self.client.put(f"{path}/your-tags", headers=self.owner,
                                         json={"your_tags": ["invalid"]}).status_code, 422)
        with self.sessions() as session:
            self.assertEqual(list(session.scalars(select(ListeningAlbumListen))), [])
            self.assertIsNotNone(session.get(ListeningAlbum, album["id"]))
            self.assertEqual(session.scalars(select(ListeningUserAlbum)).one().your_tags, [])
