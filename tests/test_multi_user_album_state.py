import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema, ensure_test_profile, seed_album_state
from tests.google_account_fixture import create_google_account
from backend.app.main import create_app
from backend.app.services import auth_service


def sample_album_state():
    return {
        "last_checked": "2026-04-18T16:14:25.872Z",
        "albums_in_progress": {},
        "completed_albums": {
            "Artist - Shared Album": {
                "artist": "Artist",
                "name": "Shared Album",
                "source": "musicbrainz",
                "listen_history": ["2026-04-18T15:45:00.000Z"],
            }
        },
        "most_recently_listened": ["Artist - Shared Album"],
    }


class MultiUserAlbumStateTests(unittest.TestCase):
    def _create_user(self, client, slug="friend", display_name="Friend"):
        from backend.app.database.engine import get_engine
        with sessionmaker(bind=get_engine(os.environ["DATABASE_URL"]))() as session:
            account = create_google_account(session, email=f"{slug}@example.com")
            token = auth_service.create_session(session, account=account)
            session.commit()
        response = client.post(
            "/api/users",
            json={"slug": slug, "display_name": display_name},
            headers={"Authorization": f"Bearer {token}"},
        )
        return response, {"Authorization": f"Bearer {token}"}

    def _client(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        with session_factory() as session:
            seed_album_state(session, ensure_test_profile(session, slug="sample-profile"), sample_album_state())

        patcher = patch.dict(
            "os.environ",
            {
                "DATABASE_URL": database_url,
                "MEDIA_DIR": temp_dir,
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return TestClient(create_app())

    def test_user_scoped_state_keeps_listens_independent_on_shared_album(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            create_user_response, friend_headers = self._create_user(client)
            self.assertEqual(create_user_response.status_code, 201)

            with patch(
                "backend.app.services.manual_album_service.album_metadata_service.get_album_metadata",
                return_value={},
            ):
                friend_create_response = client.post(
                    "/api/users/friend/albums",
                    json={
                        "artist": "Artist",
                        "name": "Shared Album",
                        "listen_date": "2026-04-18T15:45:00.000Z",
                    },
                    headers=friend_headers,
                )
            self.assertEqual(friend_create_response.status_code, 201)

            sample_state = client.get("/api/users/sample-profile/album-state").json()
            friend_state = client.get("/api/users/friend/album-state").json()

        self.assertEqual(
            sample_state["completed_albums"]["Artist - Shared Album"][
                "listen_history"
            ],
            ["2026-04-18T15:45:00.000Z"],
        )
        self.assertEqual(
            friend_state["completed_albums"]["Artist - Shared Album"][
                "listen_history"
            ],
            ["2026-04-18T15:45:00.000Z"],
        )
        self.assertEqual(friend_state["last_checked"], None)

    def test_user_scoped_listen_mutation_leaves_other_profile_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            _, friend_headers = self._create_user(client)
            album_id = client.get("/api/users/sample-profile/album-state").json()["completed_albums"][
                "Artist - Shared Album"
            ]["id"]

            response = client.post(
                f"/api/users/friend/albums/{album_id}/listens",
                json={"listened_at": "2026-04-19T12:00:00.000Z"},
                headers=friend_headers,
            )
            sample_state = client.get("/api/users/sample-profile/album-state").json()
            friend_state = client.get("/api/users/friend/album-state").json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sample_state["completed_albums"]["Artist - Shared Album"][
                "listen_history"
            ],
            ["2026-04-18T15:45:00.000Z"],
        )
        self.assertEqual(
            friend_state["completed_albums"]["Artist - Shared Album"][
                "listen_history"
            ],
            ["2026-04-19T12:00:00.000Z"],
        )

    def test_user_scoped_tags_leave_other_profile_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            _, friend_headers = self._create_user(client)
            album_id = client.get("/api/users/sample-profile/album-state").json()["completed_albums"][
                "Artist - Shared Album"
            ]["id"]
            with patch(
                "backend.app.services.manual_album_service.album_metadata_service.get_album_metadata",
                return_value={},
            ):
                client.post(
                    "/api/users/friend/albums",
                    json={
                        "artist": "Artist",
                        "name": "Shared Album",
                        "listen_date": "2026-04-18T15:45:00.000Z",
                    },
                    headers=friend_headers,
                )

            response = client.put(
                f"/api/users/friend/albums/{album_id}/your-tags",
                json={"your_tags": ["atmospheric", "cohesive"]},
                headers=friend_headers,
            )
            sample_state = client.get("/api/users/sample-profile/album-state").json()
            friend_state = client.get("/api/users/friend/album-state").json()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sample_state["completed_albums"]["Artist - Shared Album"]["your_tags"],
            [],
        )
        self.assertEqual(
            friend_state["completed_albums"]["Artist - Shared Album"]["your_tags"],
            ["atmospheric", "cohesive"],
        )

    def test_user_scoped_feedback_leaves_other_profile_unchanged(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)
            _, friend_headers = self._create_user(client)
            album_id = client.get("/api/users/sample-profile/album-state").json()["completed_albums"][
                "Artist - Shared Album"
            ]["id"]
            with patch(
                "backend.app.services.manual_album_service.album_metadata_service.get_album_metadata",
                return_value={},
            ):
                client.post(
                    "/api/users/friend/albums",
                    json={
                        "artist": "Artist",
                        "name": "Shared Album",
                        "listen_date": "2026-04-18T15:45:00.000Z",
                    },
                    headers=friend_headers,
                )

            response = client.put(
                f"/api/users/friend/albums/{album_id}/your-feedback",
                json={"rating": 9, "notes": "Locked in immediately."},
                headers=friend_headers,
            )
            sample_state = client.get("/api/users/sample-profile/album-state").json()
            friend_state = client.get("/api/users/friend/album-state").json()

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(
            sample_state["completed_albums"]["Artist - Shared Album"]["rating"]
        )
        self.assertIsNone(
            sample_state["completed_albums"]["Artist - Shared Album"]["notes"]
        )
        self.assertEqual(
            friend_state["completed_albums"]["Artist - Shared Album"]["rating"],
            9,
        )
        self.assertEqual(
            friend_state["completed_albums"]["Artist - Shared Album"]["notes"],
            "Locked in immediately.",
        )


if __name__ == "__main__":
    unittest.main()
