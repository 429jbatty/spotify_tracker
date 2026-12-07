from uuid import uuid4
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.app.database.engine import session_factory_for
from backend.app.database.models import Base
from backend.app.database.repositories.user_repository import UserRepository
from tests.database_helpers import create_schema, ensure_test_profile


class DatabaseSchemaTests(unittest.TestCase):
    def test_engine_owners_dispose_if_initialization_fails(self):
        from backend.app.job_database import job_session_factory
        from backend.app.main import create_app

        for module, start in (
            ("backend.app.main", create_app),
            ("backend.app.job_database", lambda: job_session_factory().__enter__()),
        ):
            with self.subTest(module=module):
                engine = Mock()
                with patch(f"{module}.get_engine", return_value=engine), patch(
                    f"{module}.initialize_database", side_effect=RuntimeError("failed")
                ):
                    with self.assertRaisesRegex(RuntimeError, "failed"):
                        start()
                engine.dispose.assert_called_once_with()

    def test_foreign_keys_are_enforced_for_memory_and_file_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            for url in ("sqlite:///:memory:", f"sqlite:///{Path(directory) / 'test.sqlite'}"):
                with self.subTest(url=url):
                    engine = create_schema(url)
                    try:
                        with engine.connect() as connection:
                            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)
                            with self.assertRaises(IntegrityError):
                                connection.execute(text(
                                    "INSERT INTO user_albums (user_id, album_id, your_tags) "
                                    "VALUES (999999, 999999, '[]')"
                                ))
                    finally:
                        engine.dispose()

    def test_all_model_domains_register_on_one_base(self):
        Base.registry.configure()

        mapped = {mapper.local_table.name for mapper in Base.registry.mappers}
        self.assertTrue({"accounts", "users", "albums", "album_listens", "song_events",
                         "submitted_metadata", "ingestion_sources", "album_attempts", "attempt_events",
                         "album_lookup_cache", "user_albums", "album_credit_facts"} <= mapped)
        self.assertFalse({"albums_in_progress", "spotify_streaming_events", "import_sessions"} & mapped)

    def test_in_memory_reader_cannot_roll_back_another_sessions_pending_write(self):
        engine = create_schema("sqlite://")
        self.addCleanup(engine.dispose)
        sessions = session_factory_for(engine)
        started = Event()

        def read_user():
            with sessions() as session:
                started.set()
                return UserRepository(session).get_user_by_slug("pending") is not None

        with ThreadPoolExecutor(max_workers=1) as worker, sessions() as writer:
            ensure_test_profile(writer, slug="pending")
            reader = worker.submit(read_user)
            self.assertTrue(started.wait(timeout=2))
            with self.assertRaises(TimeoutError):
                reader.result(timeout=0.1)
            writer.commit()
            self.assertTrue(reader.result(timeout=2))
        with sessions() as session:
            self.assertIsNotNone(UserRepository(session).get_user_by_slug("pending"))

    def test_api_shares_its_own_engine_across_requests_and_disposes_at_shutdown(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {
            "DATABASE_URL": "sqlite:///:memory:",
            "DATA_DIR": directory,
            "MEDIA_DIR": directory,
        }):
            from backend.app.main import create_app

            app = create_app()
            other_app = create_app()
            engine = app.state.session_factory.kw["bind"]
            self.assertIsNot(engine, other_app.state.session_factory.kw["bind"])
            with patch.object(engine, "dispose", wraps=engine.dispose) as dispose:
                with TestClient(app) as client:
                    with app.state.session_factory() as session:
                        UserRepository(session).stage_user(slug="private-test", display_name="Private Test")
                        session.commit()
                    for _ in range(2):
                        response = client.get("/api/users")
                        self.assertEqual(response.status_code, 200)
                        self.assertIn("private-test", {user["slug"] for user in response.json()})
                dispose.assert_called_once()

            with TestClient(other_app) as other_client:
                response = other_client.get("/api/users")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])

    def test_listening_tables_are_created_idempotently(self):
        with tempfile.TemporaryDirectory() as directory:
            url = f"sqlite:///{Path(directory) / 'tracker.sqlite'}"
            engine = create_schema(url)
            self.addCleanup(engine.dispose)
            create_schema(url).dispose()
            with engine.connect() as connection:
                tables = set(connection.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).scalars())
                self.assertTrue({"album_lookup_cache", "song_events", "ingestion_sources", "album_attempts"} <= tables)
                self.assertFalse({"album_metadata_cache", "spotify_streaming_events", "import_sessions"} & tables)
                self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

    def test_create_schema_creates_album_credit_facts_idempotently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_url = f"sqlite:///{Path(temp_dir) / 'tracker.sqlite'}"

            schema_engine = create_schema(database_url)
            create_schema(database_url)
            with schema_engine.connect() as connection:
                columns = {
                    row[1]
                    for row in connection.execute(
                        text("PRAGMA table_info(album_credit_facts)")
                    )
                }
                indexes = {
                    row[1]
                    for row in connection.execute(
                        text("PRAGMA index_list(album_credit_facts)")
                    )
                }

        self.assertIn("album_id", columns)
        self.assertIn("person_key", columns)
        self.assertIn("person_mbid", columns)
        self.assertIn("identity_resolution", columns)
        self.assertIn("ingestion_version", columns)
        self.assertIn("quality_flags_json", columns)
        self.assertIn("ix_album_credit_facts_person_key", indexes)
        self.assertIn("ix_album_credit_facts_role_bucket", indexes)

    def test_restart_preserves_populated_profiles_and_ignores_retired_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "current.sqlite"
            url = f"sqlite:///{path}"
            create_schema(url).dispose()
            with sqlite3.connect(path) as db:
                db.executescript("""
                    INSERT INTO accounts (id, email, created_at)
                    VALUES (1, 'owner@example.test', '2026-01-01');
                    INSERT INTO users (id, slug, display_name, is_active, owner_account_id, spotify_sync_enabled, profile_uuid)
                    VALUES (1, 'existing', 'Existing', 1, 1, 1, '11392bdb-8aa0-4b5c-9bd5-1fd6431c9b59');
                    INSERT INTO users (id, slug, display_name, is_active, profile_uuid)
                    VALUES (2, 'other', 'Other', 1, '825b5ea2-5970-41bd-894d-b62cac79300e');
                    INSERT INTO user_spotify_credentials (user_id, refresh_token) VALUES (1, 'test-token');
                    INSERT INTO albums (id, album_key, artist, name, source, entry_source, metadata_json, owner_user_id)
                    VALUES (1, 'A - B', 'A', 'B', 'manual', 'manual', '{}', 2);
                    INSERT INTO user_albums (user_id, album_id, your_tags, added_at_us, initial_origin_json)
                    VALUES (2, 1, '["lush"]', 1, '{"kind":"manual"}');
                    INSERT INTO album_listens (user_id, album_id, listened_at_us, source)
                    VALUES (2, 1, 1, 'manual');
                    CREATE TABLE app_state (key TEXT PRIMARY KEY, value TEXT);
                    INSERT INTO app_state VALUES ('last_checked', 'retired-cursor');
                """)
                before = list(db.iterdump())

            create_schema(url).dispose()
            with sqlite3.connect(path) as db:
                self.assertEqual(list(db.iterdump()), before)
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE users SET owner_account_id=1 WHERE slug='other'")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_uniqueness_allows_missing_release_groups_and_unowned_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fresh.sqlite"
            create_schema(f"sqlite:///{path}").dispose()
            with sqlite3.connect(path) as db:
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("INSERT INTO users (id,slug,display_name,is_active,profile_uuid) VALUES (5,'private','Private',1,?)", (str(uuid4()),))
                insert_album = """
                    INSERT INTO albums (album_key, artist, name, release_group_mbid, owner_user_id, source, entry_source, metadata_json)
                    VALUES (?, 'Artist', 'Title', ?, ?, 'manual', 'manual', '{}')
                """
                for i in range(2):
                    db.execute(insert_album, (str(i), None, 5))
                group = str(uuid4())
                db.execute(insert_album, ("group", group, None))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(insert_album, ("duplicate", group, None))

                db.execute("""INSERT INTO accounts (id, email, created_at)
                              VALUES (1, 'owner@example.test', '2026-01-01')""")
                add_user = (
                    "INSERT INTO users (slug, display_name, is_active, owner_account_id, profile_uuid) "
                    "VALUES (?, 'Profile', 1, ?, ?)"
                )
                for slug, owner in [("unowned", None), ("owned", 1)]:
                    db.execute(add_user, (slug, owner, str(uuid4())))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(add_user, ("duplicate", 1, str(uuid4())))
