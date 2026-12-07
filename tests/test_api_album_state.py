"""Profile state projects stable IDs and preserves the stored date precision."""

from sqlalchemy import select

from backend.app.database.models.listening import ListeningAlbumListen
from backend.app.database.repositories.listening.transaction import listening_write
from tests.authorization_fixture import AuthorizationFixture
from tests.database_helpers import seed_album_state


class ApiAlbumStateTests(AuthorizationFixture):
    def test_metadata_cached_artwork_and_legacy_dates_survive_state_and_export(self):
        from backend.app.database.models import User

        with self.sessions() as session:
            profile = session.get(User, self.listener_id)
            seed_album_state(session, profile, {"completed_albums": {"display": {
                "artist": "Artist", "name": "Album", "release_year": 1976,
                "tracklist": [{"position": 1, "title": "Opening", "credits": [["Producer", "producer", ""]]}],
                "local_image_path": "artwork/cached.jpg", "image_url": "https://example.test/cover.jpg",
                "listen_history": ["2022-01-01", "2023-02-01", "2024-04-20"],
            }}})
            with listening_write(session):
                rows = list(session.scalars(select(ListeningAlbumListen).order_by(ListeningAlbumListen.id)))
                rows[0].legacy_context_json = {**rows[0].legacy_context_json, "precision": "year", "original_listened_at": "2022"}
                rows[1].legacy_context_json = {**rows[1].legacy_context_json, "precision": "month", "original_listened_at": "2023-02"}
                ids = [row.id for row in rows]
                album_id = rows[0].album_id

        for endpoint in ("album-state", "export"):
            response = self.client.get(f"/api/users/listener/{endpoint}", headers=self.listener_headers)
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertEqual(payload["most_recently_listened"], [str(album_id)])
            album = payload["completed_albums"][str(album_id)]
            self.assertEqual(album["image_url"], "/media/artwork/cached.jpg")
            self.assertEqual(album["remote_image_url"], "https://example.test/cover.jpg")
            self.assertEqual(album["tracklist"][0]["credits"], [["Producer", "producer", ""]])
            self.assertEqual(album["release_year"], 1976)
            self.assertEqual([(row["id"], row["listened_at"], row["precision"]) for row in album["listens"]],
                             list(zip(ids, ["2022", "2023-02", "2024-04-20"], ["year", "month", "date"])))

        endpoint = f"/api/users/listener/albums/{album_id}/listens/{ids[0]}"
        response = self.client.patch(endpoint, json={"listened_at": "2022-03-01"}, headers=self.listener_headers)
        self.assertEqual(response.status_code, 200, response.text)
        edited = response.json()["listens"][0]
        self.assertEqual((edited["id"], edited["listened_at"], edited["precision"]), (ids[0], "2022-03-01", "date"))
        self.assertEqual(edited["original_listened_at"], "2022")
