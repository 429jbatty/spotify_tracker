import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from uuid import UUID

from alembic import command
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import event, inspect, text
from sqlalchemy.exc import IntegrityError

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import alembic_config, migration_connection
from backend.app.database.models import Base
from backend.app.database.schema import initialize_database


class DatabaseMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.path = self.directory / "tracker.sqlite"
        self.url = f"sqlite:///{self.path}"
        self.engine = get_engine(self.url)
        self.addCleanup(self.engine.dispose)

    def _initialize_legacy(self):
        """Exercise frozen revisions through 0004 before the runtime cutover."""
        with patch("backend.app.database.migration_runtime.APPLICATION_SCHEMA_REVISION", "0004"):
            initialize_database(self.engine)

    def test_fresh_migrated_schema_matches_model_created_schema(self):
        original = get_engine("sqlite://")
        self.addCleanup(original.dispose)
        Base.metadata.create_all(original)
        initialize_database(self.engine)

        self.assertEqual(self._schema_signature(self.engine), self._schema_signature(original))
        status = next(column for column in inspect(self.engine).get_columns("song_events") if column["name"] == "resolution_status")
        self.assertEqual(status["default"], "'pending'")
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")),
                             ScriptDirectory.from_config(alembic_config()).get_current_head())
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM users")), 0)
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

    def test_tracklist_cache_upgrade_and_downgrade_preserve_existing_product_events(self):
        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.upgrade(alembic_config(), "0007")
        with self.engine.begin() as connection:
            self.assertFalse(inspect(connection).has_table("release_tracklists"))
            connection.exec_driver_sql(
                "INSERT INTO product_events (id, event_name, occurred_at_us, properties_json) "
                "VALUES (1, 'existing_event', 10, '{}')"
            )

        initialize_database(self.engine)
        with self.engine.connect() as connection:
            self.assertTrue(inspect(connection).has_table("release_tracklists"))
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM product_events").all(), [(1,)])

        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.downgrade(alembic_config(), "0007")
        with self.engine.connect() as connection:
            self.assertFalse(inspect(connection).has_table("release_tracklists"))
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM product_events").all(), [(1,)])

    @staticmethod
    def _schema_signature(engine):
        inspector = inspect(engine)
        return {
            table: {
                "columns": [
                    (column["name"], str(column["type"]), column["nullable"], column["default"])
                    for column in inspector.get_columns(table)
                ],
                "primary_key": inspector.get_pk_constraint(table),
                "foreign_keys": sorted(inspector.get_foreign_keys(table), key=lambda fk: fk["constrained_columns"]),
                "unique_constraints": sorted(inspector.get_unique_constraints(table), key=lambda unique: (unique["name"] or "", unique["column_names"])),
                "check_constraints": inspector.get_check_constraints(table),
                "indexes": {
                    index["name"]: (
                        index["column_names"], index["unique"],
                        str(index.get("dialect_options", {}).get("sqlite_where", "")),
                    )
                    for index in inspector.get_indexes(table)
                },
            }
            for table in inspector.get_table_names()
            if table != "alembic_version"
        }

    def _populate_baseline(self, *, unversioned=False):
        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.upgrade(alembic_config(), "0001")
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO accounts (id, email, password_hash, created_at) "
                "VALUES (9, 'owner@example.test', 'fixture', '2026-01-01')"
            )
            connection.exec_driver_sql(
                "INSERT INTO users (id, slug, display_name, is_active, owner_account_id) "
                "VALUES (5, 'sample-profile', 'Existing profile', 1, 9), (6, 'other', 'Other', 1, NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO albums (id, album_key, artist, name, source, entry_source, metadata_json) "
                "VALUES (10, 'Album key', 'Artist', 'Title', 'manual', 'manual', '{}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO user_albums (user_id, album_id, your_tags) VALUES (5, 10, ?)", ('["test"]',)
            )
            connection.exec_driver_sql(
                "INSERT INTO album_listens (id, user_id, album_id, listened_at, source) "
                "VALUES (50, 5, 10, '2026-01-01', 'manual')"
            )
            connection.exec_driver_sql(
                "INSERT INTO user_app_state (user_id, key, value) VALUES (6, 'last_checked', 'cursor')"
            )
            if unversioned:
                connection.exec_driver_sql("DROP TABLE alembic_version")

    def _profile_uuids(self):
        with self.engine.connect() as connection:
            return dict(connection.exec_driver_sql("SELECT id, profile_uuid FROM users").all())

    def test_legacy_schema_requires_explicit_stamp_and_keeps_existing_data(self):
        self._populate_baseline(unversioned=True)
        with closing(sqlite3.connect(self.path)) as connection:
            before = list(connection.iterdump())
        with self.assertRaisesRegex(CommandError, "unversioned schema"):
            initialize_database(self.engine)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(list(connection.iterdump()), before)

        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.stamp(alembic_config(), "0001")
            command.upgrade(alembic_config(), "0004")
        identities = self._profile_uuids()
        self.assertEqual(set(identities), {5, 6})
        self.assertEqual(len(set(identities.values())), 2)
        self.assertTrue(all(UUID(value).version == 4 for value in identities.values()))
        initialize_database(self.engine)
        initialize_database(self.engine)
        self.assertEqual(self._profile_uuids(), identities)

        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, slug, display_name, owner_account_id FROM users ORDER BY id"
            ).all(), [(5, "sample-profile", "Existing profile", 9), (6, "other", "Other", None)])
            self.assertEqual(connection.exec_driver_sql("SELECT user_id, album_id, your_tags FROM user_albums").all(),
                             [(5, 10, '["test"]')])
            self.assertEqual(connection.exec_driver_sql("SELECT id, user_id, album_id FROM album_listens").all(),
                             [(50, 5, 10)])
            self.assertEqual(connection.exec_driver_sql("SELECT user_id, value FROM user_app_state").all(), [])
            self.assertEqual(connection.exec_driver_sql("PRAGMA integrity_check").all(), [("ok",)])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
            for value in (None, identities[5]):
                with self.assertRaises(IntegrityError), connection.begin_nested():
                    connection.exec_driver_sql(
                        "INSERT INTO users (slug, display_name, is_active, profile_uuid) VALUES ('bad', 'Bad', 1, ?)",
                        (value,),
                    )
            with self.assertRaisesRegex(IntegrityError, "profile UUID is immutable"):
                connection.exec_driver_sql("UPDATE users SET profile_uuid = 'changed' WHERE id = 5")

    def test_profile_uuid_downgrade_keeps_dependents(self):
        self._populate_baseline()
        self._initialize_legacy()
        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.downgrade(alembic_config(), "0001")
        with self.engine.connect() as connection:
            self.assertNotIn("profile_uuid", {column["name"] for column in inspect(connection).get_columns("users")})
            self.assertEqual(connection.exec_driver_sql("SELECT id, user_id, album_id FROM album_listens").all(),
                             [(50, 5, 10)])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
        self._initialize_legacy()
        self.assertEqual(set(self._profile_uuids()), {5, 6})

    def test_profile_uuid_migration_failure_restores_baseline_and_enforcement(self):
        self._populate_baseline()
        with patch("uuid.uuid4", return_value=UUID("825b5ea2-5970-41bd-894d-b62cac79300e")):
            with self.assertRaises(IntegrityError):
                initialize_database(self.engine)
        with self.engine.connect() as connection:
            self.assertNotIn("profile_uuid", {column["name"] for column in inspect(connection).get_columns("users")})
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "0001")
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM album_listens").all(), [(50,)])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
        initialize_database(self.engine)
        self.assertEqual(len(set(self._profile_uuids().values())), 2)


    def _populate_completed_partials(self):
        self._populate_baseline()
        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.upgrade(alembic_config(), "0002")
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                """
                INSERT INTO albums_in_progress (
                    id, user_id, spotify_album_id, album_name, artist, total_tracks, played_tracks,
                    first_played, last_played, completion_logged
                ) VALUES
                    (11, 5, 'logged', 'Finished', 'Artist', 1, '["a"]', 'start', 'end', 1),
                    (12, 5, 'unfinished', 'Unfinished', 'Artist', 2, '["a"]', 'start', 'end', 0),
                    (13, 6, 'logged', 'Another partial', 'Artist', 2, '["a"]', 'start', 'end', NULL)
                """
            )
            connection.exec_driver_sql(
                "INSERT INTO user_app_state (user_id, key, value) "
                "VALUES (5, 'spotify_tracking_account', 'provider-a'), (6, 'spotify_tracking_account', NULL)"
            )

    def test_completed_partial_migration_keeps_unfinished_progress_and_history(self):
        self._populate_completed_partials()
        self._initialize_legacy()
        self._initialize_legacy()

        with self.engine.connect() as connection:
            columns = {column["name"] for column in inspect(connection).get_columns("albums_in_progress")}
            self.assertNotIn("completion_logged", columns)
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, user_id, spotify_album_id, played_tracks, first_played, last_played "
                "FROM albums_in_progress ORDER BY id"
            ).all(), [(12, 5, "unfinished", '["a"]', "start", "end"), (13, 6, "logged", '["a"]', "start", "end")])
            self.assertEqual(connection.exec_driver_sql(
                "SELECT user_id, key, value FROM user_app_state ORDER BY user_id, key"
            ).all(), [(5, "spotify_tracking_account", "provider-a"), (6, "last_checked", "cursor"),
                      (6, "spotify_tracking_account", None)])
            self.assertEqual(connection.exec_driver_sql("SELECT user_id, album_id, your_tags FROM user_albums").all(),
                             [(5, 10, '["test"]')])
            self.assertEqual(connection.exec_driver_sql("SELECT id, user_id, album_id FROM album_listens").all(),
                             [(50, 5, 10)])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.downgrade(alembic_config(), "0002")
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, completion_logged FROM albums_in_progress ORDER BY id"
            ).all(), [(12, None), (13, None)])

    def test_failed_completed_partial_migration_restores_old_rows_and_schema(self):
        self._populate_completed_partials()
        original_batch = Operations.batch_alter_table

        @contextmanager
        def fail_after_batch(operations, table_name, *args, **kwargs):
            with original_batch(operations, table_name, *args, **kwargs) as batch:
                yield batch
            raise RuntimeError("Simulated failure after dropping completion marker")

        with patch.object(Operations, "batch_alter_table", fail_after_batch):
            with self.assertRaisesRegex(RuntimeError, "Simulated failure after dropping completion marker"):
                self._initialize_legacy()

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "0002")
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, completion_logged FROM albums_in_progress ORDER BY id"
            ).all(), [(11, 1), (12, 0), (13, None)])
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)

        self._initialize_legacy()
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT id FROM albums_in_progress ORDER BY id").all(),
                             [(12,), (13,)])

    def test_password_retirement_preserves_google_accounts_and_references(self):
        self._populate_baseline()
        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.upgrade(alembic_config(), "0003")
        profile_uuids = self._profile_uuids()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE accounts SET google_subject = 'google-owner' WHERE id = 9")
            connection.exec_driver_sql(
                "INSERT INTO accounts (id, email, password_hash, created_at) "
                "VALUES (11, 'prebound@example.test', 'old-hash', '2026-01-02')"
            )
            connection.exec_driver_sql("UPDATE users SET owner_account_id = 11 WHERE id = 6")
            connection.exec_driver_sql(
                "INSERT INTO account_sessions (account_id, token_hash, created_at) "
                "VALUES (9, 'bearer-hash', '2026-01-01')"
            )
            connection.exec_driver_sql(
                "INSERT INTO profile_ownership_assignments (user_id, account_id, assigned_by, assigned_at) "
                "VALUES (6, 11, 'operator_prebind', '2026-01-02')"
            )
            connection.exec_driver_sql(
                "INSERT INTO spotify_oauth_states (user_id, account_id, state_hash, created_at) "
                "VALUES (5, 9, 'oauth-hash', '2026-01-01')"
            )

        self._initialize_legacy()
        self.assertEqual(self._profile_uuids(), profile_uuids)
        with self.engine.connect() as connection:
            self.assertNotIn("password_hash", {column["name"] for column in inspect(connection).get_columns("accounts")})
            indexes = {index["name"] for index in inspect(connection).get_indexes("users")}
            self.assertIn("uq_users_owner_account_id", indexes)
            self.assertNotIn("ix_users_owner_account_id", indexes)
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, email, google_subject FROM accounts ORDER BY id"
            ).all(), [(9, "owner@example.test", "google-owner"), (11, "prebound@example.test", None)])
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, owner_account_id FROM users ORDER BY id"
            ).all(), [(5, 9), (6, 11)])
            self.assertEqual(connection.exec_driver_sql(
                "SELECT account_id, token_hash FROM account_sessions"
            ).all(), [(9, "bearer-hash")])
            self.assertEqual(connection.exec_driver_sql(
                "SELECT user_id, account_id, assigned_by FROM profile_ownership_assignments"
            ).all(), [(6, 11, "operator_prebind")])
            self.assertEqual(connection.exec_driver_sql(
                "SELECT user_id, account_id, state_hash FROM spotify_oauth_states"
            ).all(), [(5, 9, "oauth-hash")])
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)
            with self.assertRaisesRegex(IntegrityError, "profile UUID is immutable"):
                connection.exec_driver_sql("UPDATE users SET profile_uuid = 'changed' WHERE id = 5")
            with self.assertRaises(IntegrityError):
                connection.exec_driver_sql("UPDATE users SET owner_account_id = 9 WHERE id = 6")

        with patch.dict(os.environ, {"DATABASE_URL": self.url}):
            command.downgrade(alembic_config(), "0003")
        self.assertEqual(self._profile_uuids(), profile_uuids)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql(
                "SELECT id, password_hash FROM accounts ORDER BY id"
            ).all(), [(9, "retired"), (11, "retired")])
            password_column = next(
                column for column in inspect(connection).get_columns("accounts") if column["name"] == "password_hash"
            )
            self.assertFalse(password_column["nullable"])
            indexes = {index["name"] for index in inspect(connection).get_indexes("users")}
            self.assertIn("ix_users_owner_account_id", indexes)
            self.assertIn("uq_users_owner_account_id", indexes)
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

    def test_empty_version_table_does_not_bypass_legacy_guard(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
            connection.exec_driver_sql("CREATE TABLE legacy (data TEXT)")
        with self.assertRaisesRegex(CommandError, "unversioned schema"):
            initialize_database(self.engine)

    def test_unknown_database_revision_is_rejected(self):
        self._populate_baseline()
        with self.engine.begin() as connection:
            connection.exec_driver_sql("UPDATE alembic_version SET version_num = 'unknown'")

        with self.assertRaisesRegex(CommandError, "Can't locate revision identified by 'unknown'"):
            initialize_database(self.engine)

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "unknown")
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)

    @contextmanager
    def _add_test_revision(self, body: str):
        config = alembic_config()
        revisions = Path(config.get_main_option("script_location")) / "versions"
        # Synthetic engine/rollback tests use their own chain, not the real opt-in 0005.
        legacy = self.directory / "legacy_versions"
        legacy.mkdir()
        for path in revisions.glob("000[1-4]_*.py"):
            (legacy / path.name).write_text(path.read_text())
        config.set_main_option("version_locations", os.pathsep.join([str(legacy), str(self.directory)]))
        (self.directory / "0005_test_revision.py").write_text(dedent(body))
        with patch("backend.app.database.migration_runtime.alembic_config", return_value=config), \
             patch("backend.app.database.migration_runtime.APPLICATION_SCHEMA_REVISION", "0005"):
            yield

    def test_repeated_initialization_at_configured_head_skips_migration_sql(self):
        self._initialize_legacy()
        statements = []

        def record_statement(_connection, _cursor, statement, *_args):
            statements.append(statement.strip().lower())

        with self._add_test_revision("""
            revision = "0005"
            down_revision = "0004"

            def upgrade():
                pass
        """):
            initialize_database(self.engine)
            event.listen(self.engine, "before_cursor_execute", record_statement)
            try:
                initialize_database(self.engine)
                initialize_database(self.engine)
            finally:
                event.remove(self.engine, "before_cursor_execute", record_statement)

        self.assertTrue(any(sql.startswith("select") and "alembic_version" in sql for sql in statements))
        self.assertEqual([sql for sql in statements if sql.startswith("pragma foreign_key")], [])
        self.assertEqual([
            sql for sql in statements
            if "alembic_version" in sql and not sql.startswith(("pragma", "select"))
        ], [])
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "0005")
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)

    def test_later_batch_revision_preserves_listens_constraints_and_foreign_keys(self):
        self._initialize_legacy()
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO users (id, slug, display_name, is_active, profile_uuid) "
                "VALUES (1, 'sample-profile', 'Sample Profile', 1, '825b5ea2-5970-41bd-894d-b62cac79300e')"
            )
            connection.exec_driver_sql(
                "INSERT INTO albums (id, album_key, artist, name, source, entry_source, metadata_json) "
                "VALUES (10, 'Album key', 'Artist', 'Title', 'manual', 'manual', '{}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO album_listens (id, user_id, album_id, listened_at, source) "
                "SELECT 50, id, 10, '2026-01-01', 'manual' FROM users WHERE slug = 'sample-profile'"
            )

        with self._add_test_revision("""
            from alembic import op
            import sqlalchemy as sa

            revision = "0005"
            down_revision = "0004"

            def upgrade():
                with op.batch_alter_table("album_listens", recreate="always") as batch:
                    batch.add_column(sa.Column("provenance", sa.String(), nullable=False, server_default="legacy"))
                op.execute("UPDATE album_listens SET provenance = source")
        """):
            initialize_database(self.engine)
            initialize_database(self.engine)

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "0005")
            self.assertEqual(
                connection.execute(text("SELECT id, album_id, listened_at, source, provenance FROM album_listens")).all(),
                [(50, 10, "2026-01-01", "manual", "manual")],
            )
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)
            with self.assertRaises(IntegrityError):
                connection.exec_driver_sql("DELETE FROM albums WHERE id = 10")
            with self.assertRaises(IntegrityError):
                connection.exec_driver_sql(
                    "INSERT INTO album_listens (user_id, album_id, listened_at, source) "
                    "SELECT user_id, album_id, listened_at, source FROM album_listens"
                )

    def test_failed_revision_rolls_back_ddl_and_releases_the_lock(self):
        self._initialize_legacy()
        with self._add_test_revision("""
            from alembic import op
            import sqlalchemy as sa

            revision = "0005"
            down_revision = "0004"

            def upgrade():
                op.create_table("partial_upgrade", sa.Column("id", sa.Integer(), primary_key=True))
                raise RuntimeError("Simulated migration failure")
        """):
            with self.assertRaisesRegex(RuntimeError, "Simulated migration failure"):
                initialize_database(self.engine)

        initialize_database(self.engine)
        self.assertFalse(inspect(self.engine).has_table("partial_upgrade"))
        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")),
                             ScriptDirectory.from_config(alembic_config()).get_current_head())

    def test_migration_cannot_commit_invalid_foreign_keys(self):
        self._populate_baseline()
        self._initialize_legacy()
        with self._add_test_revision("""
            from alembic import op

            revision = "0005"
            down_revision = "0004"

            def upgrade():
                op.execute("UPDATE album_listens SET user_id = 999 WHERE id = 50")
        """):
            with self.assertRaisesRegex(CommandError, "foreign-key integrity check failed"):
                initialize_database(self.engine)

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")), "0004")
            self.assertEqual(connection.scalar(text("SELECT user_id FROM album_listens WHERE id = 50")), 5)
            self.assertEqual(connection.scalar(text("PRAGMA foreign_keys")), 1)

    def test_processes_wait_for_the_shared_file_lock_then_initialize(self):
        start = (
            "from backend.app.database.engine import get_engine; "
            "from backend.app.database.schema import initialize_database; "
            "print('ready', flush=True); "
            "initialize_database(get_engine())"
        )
        env = {**os.environ, "DATABASE_URL": self.url}
        children = []
        try:
            with migration_connection(self.engine) as connection:
                for _ in range(2):
                    child = subprocess.Popen(
                        [sys.executable, "-c", start], env=env, stdout=subprocess.PIPE, text=True,
                    )
                    children.append(child)
                    self.assertEqual(child.stdout.readline().strip(), "ready")
                    with self.assertRaises(subprocess.TimeoutExpired):
                        child.wait(timeout=0.2)
                self.assertFalse(inspect(connection).has_table("alembic_version"))
            for child in children:
                self.assertEqual(child.wait(timeout=10), 0)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
                child.stdout.close()

        with self.engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")),
                             ScriptDirectory.from_config(alembic_config()).get_current_head())
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM users")), 0)

    def test_file_lock_times_out_before_starting_sqlite_initialization(self):
        second_engine = get_engine(f"sqlite:///{self.path.as_uri()}?uri=1")
        self.addCleanup(second_engine.dispose)
        with migration_connection(self.engine), patch(
            "backend.app.database.migration_runtime.LOCK_TIMEOUT_SECONDS", 0.1
        ):
            with self.assertRaisesRegex(TimeoutError, "SQLite migration lock"):
                initialize_database(second_engine)
        self.assertFalse(inspect(self.engine).has_table("alembic_version"))

    def test_shared_in_memory_engine_initializes_once(self):
        engine = get_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(initialize_database, engine)
            second = executor.submit(initialize_database, engine)
            first.result(timeout=5)
            second.result(timeout=5)
        with engine.connect() as connection:
            self.assertEqual(connection.scalar(text("SELECT version_num FROM alembic_version")),
                             ScriptDirectory.from_config(alembic_config()).get_current_head())
            self.assertEqual(connection.scalar(text("SELECT COUNT(*) FROM users")), 0)
