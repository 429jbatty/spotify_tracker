"""Verify independent profile history and feedback on one shared album identity."""

from backend.app.database.repositories.album_records import listen_time
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.services.listening.plays import utc_us
from tests.authorization_fixture import AuthorizationFixture
from tests.database_helpers import stage_shared_album


class MultiUserAlbumStateTests(AuthorizationFixture):
    def test_shared_catalog_preserves_each_profiles_listens_tags_and_feedback(self):
        with self.sessions() as session, listening_write(session):
            album = stage_shared_album(session, artist="Artist", name="Shared Album")
            session.flush()
            album_id = album.id
            library = ListeningLibraryRepository(session, self.listener_id)
            library.manual_listen(album_id, listened_at_us=listen_time("2025-01-01")[0], now_us=utc_us())

        outside = f"/api/users/outside/albums/{album_id}"
        listener = f"/api/users/listener/albums/{album_id}"
        added = self.client.post(f"{outside}/listens", json={"listened_at": "2025-01-02"}, headers=self.outside_headers)
        self.assertEqual(added.status_code, 200, added.text)
        tagged = self.client.put(f"{outside}/your-tags", json={"your_tags": ["lush"]}, headers=self.outside_headers)
        self.assertEqual(tagged.status_code, 200, tagged.text)
        rated = self.client.put(f"{outside}/your-feedback", json={"rating": 10, "notes": "Personal"},
                                headers=self.outside_headers)
        self.assertEqual(rated.status_code, 200, rated.text)
        other_id = rated.json()["listens"][0]["id"]
        crossed = self.client.delete(f"{listener}/listens/{other_id}", headers=self.listener_headers)
        self.assertEqual(crossed.status_code, 404)
        records = [self.client.get(f"/api/users/{name}/album-state").json()["completed_albums"][str(album_id)]
                   for name in ("listener", "outside")]
        self.assertEqual([row["listens"][0]["listened_at"] for row in records], ["2025-01-01", "2025-01-02"])
        self.assertEqual([row["your_tags"] for row in records], [[], ["lush"]])
        self.assertEqual([row["rating"] for row in records], [None, 10])
        self.assertEqual([row["notes"] for row in records], [None, "Personal"])
