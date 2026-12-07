import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from structlog.contextvars import get_contextvars

from backend.app.authorization import AuthorizedProfile
from tests.database_helpers import create_schema, ensure_test_profile
from tests.google_account_fixture import create_google_account, stage_google_session
from backend.app.main import create_app
from backend.app.database.models.listening import ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.services.listening.plays import utc_us
from tests.database_helpers import stage_shared_album
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.library import activity, entrypoints as library_actions


class ManualActivityLoggingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_url = f"sqlite:///{Path(self.directory.name) / 'activity.sqlite'}"
        self.engine = create_schema(self.database_url)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)
        with self.sessions() as session:
            user = ensure_test_profile(session, slug="sample-profile")
            account = create_google_account(session, email="owner@example.com")
            user.owner_account_id = account.id
            self.user_id = user.id
            token = stage_google_session(session, account=account)
            session.commit()
        environment = patch.dict("os.environ", {"DATABASE_URL": self.database_url, "MEDIA_DIR": self.directory.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.client = TestClient(create_app())
        self.client.headers.update({"Authorization": f"Bearer {token}"})
        self.events = []

        class Logger:
            def info(inner, event, **fields):
                self.events.append({"event": event, **fields, **get_contextvars()})

        logger_patch = patch.object(activity.structlog, "get_logger", return_value=Logger())
        logger_patch.start()
        self.addCleanup(logger_patch.stop)

    def profile(self):
        with self.sessions() as session:
            user = UserRepository(session).require_user_by_slug("sample-profile")
            return AuthorizedProfile(user.id, user.profile_uuid, user.slug, user.owner_account_id)

    def create_album(self, path="/api/users/sample-profile/albums", **values):
        with patch("backend.app.services.library.entrypoints.prepare_manual_metadata", return_value=None):
            return self.client.post(path, json={"artist": "Artist", "name": "Record", **values})

    def test_manual_creation_listen_deletion_and_request_context(self):
        response = self.create_album(listen_date="2026-01-01T00:00:00Z")
        self.assertEqual(response.status_code, 201)
        album_id = response.json()["id"]
        self.assertEqual([e["event"] for e in self.events], ["album_manually_added", "album_listen_added"])
        for event in self.events:
            self.assertEqual((event["user_id"], event["profile_slug"], event["album_id"]), (self.user_id, "sample-profile", album_id))
            self.assertEqual((event["album_artist"], event["album_title"], event["action_source"]), ("Artist", "Record", "manual"))
            self.assertTrue(event.get("request_id"))
        self.events.clear()
        path = f"/api/users/sample-profile/albums/{album_id}/listens"
        added = self.client.post(path, json={"listened_at": "2026-01-01T00:00:00Z"})
        self.assertEqual(added.status_code, 200)
        with self.sessions() as session:
            ids = list(session.scalars(select(ListeningAlbumListen.id).where(ListeningAlbumListen.album_id == album_id)))
        self.assertEqual(len(ids), 2)  # Explicit manual repeats are separate listens.
        self.assertEqual(self.client.delete(f"{path}/{ids[-1]}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/users/sample-profile/albums/{album_id}").status_code, 204)
        self.assertEqual([e["event"] for e in self.events], ["album_listen_added", "album_listen_removed", "album_removed"])
        with self.sessions() as session:
            self.assertIsNotNone(session.get(ListeningAlbum, album_id))
            self.assertIsNone(session.scalar(select(ListeningUserAlbum).where(ListeningUserAlbum.album_id == album_id)))

    def test_reusing_membership_logs_only_the_new_listen(self):
        created = self.create_album(listen_date="2026-01-01T00:00:00Z")
        self.assertEqual(created.status_code, 201)
        self.events.clear()
        repeated = self.create_album(listen_date="2026-01-02T00:00:00Z")
        self.assertEqual(repeated.status_code, 201)
        self.assertEqual(repeated.json()["id"], created.json()["id"])
        self.assertEqual([e["event"] for e in self.events], ["album_listen_added"])
        self.events.clear()
        self.assertEqual(self.create_album(listen_date="2026-01-02T00:00:00Z").status_code, 201)
        self.assertEqual(self.events, [])

    def test_metadata_lookup_does_not_hold_sqlite_writer_lock(self):
        import sqlite3
        database_path = Path(self.directory.name) / "activity.sqlite"
        lock_acquired = []
        def lookup(*args, **kwargs):
            with sqlite3.connect(database_path, timeout=0.1) as connection:
                connection.execute("BEGIN IMMEDIATE")
                lock_acquired.append(True)
                connection.rollback()
            return None
        with patch("backend.app.services.library.entrypoints.prepare_manual_metadata", side_effect=lookup):
            response = self.client.post("/api/users/sample-profile/albums", json={"artist": "Artist", "name": "Record"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(lock_acquired, [True])
        self.assertEqual([e["event"] for e in self.events], ["album_manually_added"])

    def test_unauthorized_requests_do_not_emit_activity(self):
        unauthorized = self.client.post("/api/users/sample-profile/albums", json={"artist": "Other", "name": "Other"}, headers={"Authorization": ""})
        self.assertIn(unauthorized.status_code, (401, 403))
        self.assertEqual(self.events, [])

    def test_shared_album_and_implicit_membership_are_user_scoped(self):
        with self.sessions() as session:
            other = ensure_test_profile(session, slug="other")
            other_id = other.id
            session.commit()
            with listening_write(session):
                album = stage_shared_album(session, artist="Shared", name="Album")
                session.flush()
                album_id = album.id
                ListeningLibraryRepository(session, other_id).ensure(album_id, now_us=utc_us(), origin={"kind": "manual"})
        with self.sessions() as session:
            library_actions.add_listen(session, self.profile(), album_id, "2026-01-01T00:00:00Z")
        self.assertEqual([e["event"] for e in self.events], ["album_manually_added", "album_listen_added"])
        self.assertTrue(all(e["user_id"] == self.user_id for e in self.events))
        self.events.clear()
        with self.sessions() as session:
            library_actions.remove_album(session, self.profile(), album_id)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(ListeningAlbum, album_id))
            self.assertIsNotNone(session.scalar(select(ListeningUserAlbum).where(ListeningUserAlbum.user_id == other_id, ListeningUserAlbum.album_id == album_id)))
        self.assertEqual([e["event"] for e in self.events], ["album_removed"])

    def test_failed_commit_emits_nothing_and_logging_failure_does_not_fail_write(self):
        with self.sessions() as session:
            user = UserRepository(session).require_user_by_slug("sample-profile")
            profile = AuthorizedProfile(user.id, user.profile_uuid, user.slug, user.owner_account_id)
        with patch("backend.app.services.library.entrypoints.prepare_manual_metadata", return_value=None), patch.object(
            Session, "flush", side_effect=RuntimeError("commit failed"),
        ):
            with self.assertRaises(RuntimeError):
                library_actions.create_manual_album(profile, self.sessions, {"artist": "X", "name": "Y"})
        self.assertEqual(self.events, [])
        with patch.object(activity.structlog, "get_logger", side_effect=RuntimeError("logging failed")):
            response = self.create_album()
        self.assertEqual(response.status_code, 201)
        with self.sessions() as session:
            self.assertIsNotNone(session.get(ListeningAlbum, response.json()["id"]))

    def test_feedback_events_follow_replacement_semantics_without_note_text(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        path = f"/api/users/sample-profile/albums/{album_id}/your-feedback"
        self.assertEqual(self.client.put(path, json={"rating": 7, "notes": " private note "}).status_code, 200)
        self.assertEqual([e["event"] for e in self.events], ["album_rating_changed", "album_note_changed"])
        self.assertEqual([(e["change"], e.get("rating")) for e in self.events], [("added", 7), ("added", None)])
        self.assertNotIn("private note", repr(self.events))
        self.events.clear()
        self.assertEqual(self.client.put(path, json={"rating": 7, "notes": "private note"}).status_code, 200)
        self.assertEqual(self.events, [])
        self.assertEqual(self.client.put(path, json={"rating": 8, "notes": "different"}).status_code, 200)
        self.assertEqual([e["change"] for e in self.events], ["updated", "updated"])
        self.events.clear()
        self.assertEqual(self.client.put(f"/api/users/sample-profile/albums/{album_id}/your-feedback", json={}).status_code, 200)
        self.assertEqual([e["event"] for e in self.events], ["album_rating_removed", "album_note_removed"])
        self.events.clear()
        self.assertEqual(self.client.put(path, json={"rating": 11}).status_code, 422)
        self.assertEqual(self.events, [])

    def test_tag_events_report_normalized_changes_and_ignore_reordering(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        path = f"/api/users/sample-profile/albums/{album_id}/your-tags"
        self.assertEqual(self.client.put(path, json={"your_tags": [" raw ", "lush", "raw"]}).status_code, 200)
        self.assertEqual(len(self.events), 1)
        self.assertEqual((self.events[0]["added_tags"], self.events[0]["removed_tags"]), (["lush", "raw"], []))
        self.events.clear()
        self.assertEqual(self.client.put(path, json={"your_tags": ["lush", "raw"]}).status_code, 200)
        self.assertEqual(self.events, [])
        self.assertEqual(self.client.put(f"/api/users/sample-profile/albums/{album_id}/your-tags", json={"your_tags": ["lush", "noisy"]}).status_code, 200)
        self.assertEqual((self.events[0]["added_tags"], self.events[0]["removed_tags"]), (["noisy"], ["raw"]))
        self.events.clear()
        self.assertEqual(self.client.put(path, json={"your_tags": ["invalid"]}).status_code, 422)
        self.assertEqual(self.events, [])

    def test_feedback_and_tag_failures_do_not_emit_or_commit(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        for update in (
            lambda session: library_actions.update_feedback(session, self.profile(), album_id, rating=8, notes="secret"),
            lambda session: library_actions.update_tags(session, self.profile(), album_id, ["lush"]),
        ):
            with self.sessions() as session, patch.object(session, "flush", side_effect=RuntimeError("write failed")):
                with self.assertRaises(RuntimeError):
                    update(session)
            self.assertEqual(self.events, [])
        with self.sessions() as session:
            membership = session.scalar(select(ListeningUserAlbum).where(ListeningUserAlbum.user_id == self.user_id, ListeningUserAlbum.album_id == album_id))
            self.assertIsNone(membership.rating)
            self.assertIsNone(membership.notes)
            self.assertEqual(membership.your_tags, [])

    def test_concurrent_identical_feedback_and_tags_emit_once(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        profile = self.profile()
        for update in (
            lambda session: library_actions.update_feedback(session, profile, album_id, rating=8, notes=None),
            lambda session: library_actions.update_tags(session, profile, album_id, ["lush"]),
        ):
            ready = threading.Barrier(2)
            def run():
                with self.sessions() as session:
                    ready.wait(timeout=5)
                    update(session)
            with ThreadPoolExecutor(max_workers=2) as pool:
                for future in [pool.submit(run) for _ in range(2)]:
                    future.result(timeout=15)
        self.assertEqual([e["event"] for e in self.events], ["album_rating_changed", "album_tags_changed"])

    def test_repository_feedback_does_not_emit_manual_activity(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        with self.sessions() as session, listening_write(session):
            member = ListeningLibraryRepository(session, self.user_id).membership(album_id)
            member.rating, member.notes, member.your_tags = 8, "imported", ["lush"]
        self.assertEqual(self.events, [])

    def test_repository_listen_does_not_emit_manual_activity(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        with self.sessions() as session, listening_write(session):
            ListeningLibraryRepository(session, self.user_id).manual_listen(album_id, listened_at_us=1, now_us=utc_us())
        self.assertEqual(self.events, [])

    def test_concurrent_explicit_listens_are_both_recorded(self):
        album_id = self.create_album().json()["id"]
        self.events.clear()
        ready, profile = threading.Barrier(2), self.profile()
        def add_listen():
            with self.sessions() as session:
                ready.wait(timeout=5)
                library_actions.add_listen(session, profile, album_id, "2026-01-01T00:00:00Z")
        with ThreadPoolExecutor(max_workers=2) as pool:
            for future in [pool.submit(add_listen) for _ in range(2)]:
                future.result(timeout=15)
        self.assertEqual([event["event"] for event in self.events], ["album_listen_added", "album_listen_added"])
        with self.sessions() as session:
            self.assertEqual(len(session.scalars(select(ListeningAlbumListen).where(ListeningAlbumListen.album_id == album_id)).all()), 2)


if __name__ == "__main__":
    unittest.main()
