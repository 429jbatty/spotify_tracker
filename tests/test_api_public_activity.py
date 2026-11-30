import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from tests.database_helpers import create_schema, ensure_test_profile, seed_album_state
from backend.app.main import create_app
from backend.app.database.models import User
from backend.app.database.repositories.user_repository import UserRepository


class PublicActivityApiTests(unittest.TestCase):
    def _client(self, temp_dir):
        database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
        engine = create_schema(database_url)
        session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

        with session_factory() as session:
            UserRepository(session).create_user(
                slug="friend",
                display_name="Friend",
            )
            UserRepository(session).create_user(
                slug="smoke-test",
                display_name="smoke test",
            )
            inactive = User(slug="inactive", display_name="Inactive", is_active=False)
            session.add(inactive)
            session.commit()
            seed_album_state(
                session, ensure_test_profile(session, slug="sample-profile", display_name="Sample Profile"),
                {
                    "last_checked": None,
                    "albums_in_progress": {},
                    "completed_albums": {
                        "Artist One - Older Album": {
                            "artist": "Artist One",
                            "name": "Older Album",
                            "image_url": "https://example.com/older.jpg",
                            "source": "manual",
                            "listen_history": ["2026-04-18T15:45:00.000Z"],
                            "rating": 9,
                            "notes": "private note",
                            "your_tags": ["private-tag"],
                        },
                        "Artist One - Replay Album": {
                            "artist": "Artist One",
                            "name": "Replay Album",
                            "image_url": "https://example.com/replay.jpg",
                            "release_year": 2011,
                            "source": "manual",
                            "listen_history": [
                                "2026-04-01T15:45:00.000",
                                "2026-04-18T15:45:00.000Z",
                            ],
                        },
                    },
                    "most_recently_listened": [
                        "Artist One - Replay Album",
                        "Artist One - Older Album",
                    ],
                }
            )
            seed_album_state(
                session, UserRepository(session).require_user_by_slug("friend"),
                {
                    "last_checked": None,
                    "albums_in_progress": {},
                    "completed_albums": {
                        "Artist Two - Newer Album": {
                            "artist": "Artist Two",
                            "name": "Newer Album",
                            "local_image_path": "artwork/newer.jpg",
                            "release_year": 1997,
                            "source": "manual",
                            "listen_history": ["2026-04-19T15:45:00.000Z"],
                        },
                        "Artist Three - Missing Art": {
                            "artist": "Artist Three",
                            "name": "Missing Art",
                            "release_year": 2015,
                            "source": "manual",
                            "listen_history": ["2026-04-17T15:45:00.000Z"],
                        },
                    },
                    "most_recently_listened": [
                        "Artist Two - Newer Album",
                        "Artist Three - Missing Art",
                    ],
                }
            )
            seed_album_state(
                session, UserRepository(session).require_user_by_slug("smoke-test"),
                {
                    "last_checked": None,
                    "albums_in_progress": {},
                    "completed_albums": {
                        "Demo Artist - Demo Album": {
                            "artist": "Demo Artist",
                            "name": "Demo Album",
                            "image_url": "https://example.com/demo.jpg",
                            "release_year": 2021,
                            "source": "manual",
                            "listen_history": ["2026-04-16T15:45:00.000Z"],
                        },
                    },
                    "most_recently_listened": ["Demo Artist - Demo Album"],
                }
            )
            seed_album_state(
                session, UserRepository(session).require_user_by_slug("inactive"),
                {
                    "last_checked": None,
                    "albums_in_progress": {},
                    "completed_albums": {
                        "Hidden Artist - Hidden Album": {
                            "artist": "Hidden Artist",
                            "name": "Hidden Album",
                            "image_url": "https://example.com/hidden.jpg",
                            "source": "manual",
                            "listen_history": ["2026-04-20T15:45:00.000Z"],
                        },
                    },
                    "most_recently_listened": ["Hidden Artist - Hidden Album"],
                }
            )
            session.execute(
                text(
                    "UPDATE albums SET metadata_json = :metadata_json "
                    "WHERE name = :album_name"
                ),
                {"metadata_json": '{"broken":', "album_name": "Newer Album"},
            )
            session.commit()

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

    def test_recent_listens_returns_latest_public_album_fields_only(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)

            response = client.get("/api/public/recent-listens?limit=2")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            [
                (
                    album["listener_display_name"],
                    album["listened_at"],
                    album["artist"],
                    album["name"],
                )
                for album in payload
            ],
            [
                (
                    "Friend",
                    "2026-04-19T15:45:00.000Z",
                    "Artist Two",
                    "Newer Album",
                ),
                (
                    "Sample Profile",
                    "2026-04-18T15:45:00.000Z",
                    "Artist One",
                    "Replay Album",
                ),
            ],
        )
        self.assertEqual(payload[0]["image_url"], "/media/artwork/newer.jpg")
        self.assertEqual(
            set(payload[0].keys()),
            {
                "listen_id",
                "listener_display_name",
                "listened_at",
                "album_id",
                "album_key",
                "artist",
                "name",
                "image_url",
            },
        )
        self.assertFalse(
            any(album["listener_display_name"] == "Inactive" for album in payload)
        )
        self.assertNotIn("rating", payload[0])
        self.assertNotIn("notes", payload[0])
        self.assertNotIn("your_tags", payload[0])

    def test_splash_returns_public_profile_activity(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            client = self._client(temp_dir)

            response = client.get("/api/public/splash")

        self.assertEqual(response.status_code, 200)
        payload = response.json()

        self.assertEqual(
            [user["slug"] for user in payload["featured_users"]],
            ["friend", "sample-profile", "smoke-test"],
        )
        friend = payload["featured_users"][0]
        self.assertEqual(friend["display_name"], "Friend")
        self.assertEqual(friend["public_display_name"], "Friend")
        self.assertEqual(friend["profile_url"], "/friend")
        self.assertEqual(friend["total_albums"], 2)
        self.assertEqual(friend["total_listens"], 2)
        self.assertEqual(friend["replay_rate_30d"], 0.0)
        self.assertNotIn("profile_badge", friend)
        self.assertEqual(friend["top_artist"], "Artist Two")
        self.assertEqual(friend["top_artist_listen_count"], 1)
        self.assertEqual(
            friend["top_album"],
            {"title": "Newer Album", "artist": "Artist Two", "listen_count": 1},
        )
        self.assertEqual(friend["most_listened_era"], {"label": "1990s", "listen_count": 1})
        self.assertIsNone(friend["most_replayed_recently"])
        self.assertEqual(friend["last_updated"], "2026-04-19T15:45:00.000Z")
        self.assertEqual(friend["recent_album_covers"], ["/media/artwork/newer.jpg"])

        sample_profile = payload["featured_users"][1]
        self.assertEqual(sample_profile["public_display_name"], "Sample Profile")
        self.assertEqual(sample_profile["total_albums"], 2)
        self.assertEqual(sample_profile["total_listens"], 3)
        self.assertEqual(sample_profile["replay_rate_30d"], 0.5)
        self.assertNotIn("profile_badge", sample_profile)
        self.assertEqual(sample_profile["top_artist"], "Artist One")
        self.assertEqual(sample_profile["top_artist_listen_count"], 3)
        self.assertEqual(
            sample_profile["top_album"],
            {"title": "Replay Album", "artist": "Artist One", "listen_count": 2},
        )
        self.assertEqual(sample_profile["most_listened_era"], {"label": "2010s", "listen_count": 2})
        self.assertEqual(
            sample_profile["most_replayed_recently"],
            {
                "title": "Replay Album",
                "artist": "Artist One",
                "replay_count": 1,
                "window_days": 30,
            },
        )

        smoke_test = payload["featured_users"][2]
        self.assertEqual(smoke_test["display_name"], "smoke test")
        self.assertEqual(smoke_test["public_display_name"], "Demo Listener")
        self.assertNotIn("profile_badge", smoke_test)
        self.assertEqual(smoke_test["profile_url"], "/smoke-test")

        self.assertNotIn("inactive", [user["slug"] for user in payload["featured_users"]])

        activity = payload["recent_activity"]
        self.assertEqual(
            [
                (item["user_display_name"], item["album_title"], item["timestamp"])
                for item in activity
            ],
            [
                ("Friend", "Newer Album", "2026-04-19T15:45:00.000Z"),
                ("Sample Profile", "Replay Album", "2026-04-18T15:45:00.000Z"),
                ("Sample Profile", "Older Album", "2026-04-18T15:45:00.000Z"),
                ("Friend", "Missing Art", "2026-04-17T15:45:00.000Z"),
                ("smoke test", "Demo Album", "2026-04-16T15:45:00.000Z"),
                ("Sample Profile", "Replay Album", "2026-04-01T15:45:00.000"),
            ],
        )
        self.assertTrue(all(item["type"] == "listen" for item in activity))
        self.assertTrue(all(isinstance(item["listen_id"], int) for item in activity))
        self.assertEqual(len({item["listen_id"] for item in activity}), len(activity))
        self.assertEqual(activity[0]["album_cover_url"], "/media/artwork/newer.jpg")
        self.assertEqual(activity[0]["text"], "Friend listened to Newer Album.")
        self.assertFalse(
            any(item["user_display_name"] == "Inactive" for item in activity)
        )

    def test_splash_returns_at_most_twenty_strictly_latest_listens(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            engine = create_schema(database_url)
            session_factory = sessionmaker(
                bind=engine,
                autoflush=False,
                autocommit=False,
            )
            with session_factory() as session:
                UserRepository(session).create_user(
                    slug="listener",
                    display_name="Listener",
                )
                completed_albums = {
                    f"Artist - Album {day:02d}": {
                        "artist": "Artist",
                        "name": f"Album {day:02d}",
                        "source": "manual",
                        "listen_history": [f"2026-05-{day:02d}T12:00:00.000Z"],
                    }
                    for day in range(2, 21)
                }
                completed_albums.update(
                    {
                        "Artist - Offset Newest": {
                            "artist": "Artist",
                            "name": "Offset Newest",
                            "source": "manual",
                            "listen_history": ["2026-05-21T14:00:00+02:00"],
                        },
                        "Artist - Offset Oldest": {
                            "artist": "Artist",
                            "name": "Offset Oldest",
                            "source": "manual",
                            "listen_history": ["2026-05-02T13:00:00+14:00"],
                        },
                    }
                )
                seed_album_state(
                    session, UserRepository(session).require_user_by_slug("listener"),
                    {
                        "last_checked": None,
                        "albums_in_progress": {},
                        "completed_albums": completed_albums,
                        "most_recently_listened": list(completed_albums),
                    }
                )

            with patch.dict(
                "os.environ",
                {"DATABASE_URL": database_url, "MEDIA_DIR": temp_dir},
            ):
                response = TestClient(create_app()).get("/api/public/splash")

        self.assertEqual(response.status_code, 200)
        activity = response.json()["recent_activity"]
        self.assertEqual(len(activity), 20)
        self.assertEqual(activity[0]["album_title"], "Offset Newest")
        self.assertEqual(activity[-1]["album_title"], "Album 02")
        self.assertNotIn("Offset Oldest", [item["album_title"] for item in activity])

    def test_splash_handles_empty_database(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"
            create_schema(database_url)
            patcher = patch.dict(
                "os.environ",
                {
                    "DATABASE_URL": database_url,
                    "MEDIA_DIR": temp_dir,
                },
            )
            patcher.start()
            self.addCleanup(patcher.stop)
            client = TestClient(create_app())

            response = client.get("/api/public/splash")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["featured_users"], [])
        self.assertEqual(response.json()["recent_activity"], [])


if __name__ == "__main__":
    unittest.main()
