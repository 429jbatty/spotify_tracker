"""Rehearse 0006 against populated 0005 history, including automatic evidence."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from alembic.operations import BatchOperations
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.app.database.engine import get_engine
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.schema import initialize_database
from backend.app.services.listening.completion import rebuild_affected
from tests.listening_persistence_fixture import GROUP, RELEASE, NOW, ListeningPersistenceFixture, reference, upgrade


class ListenSourceMigrationTests(unittest.TestCase):
    plays = ListeningPersistenceFixture.plays

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.engine = get_engine("sqlite:///" + str(Path(temp.name) / "before.sqlite"))
        self.addCleanup(self.engine.dispose)
        upgrade(self.engine, "0005")
        self.album_id = 1
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        with self.engine.begin() as c:
            for user in (1, 2):
                c.exec_driver_sql("INSERT INTO users (id,slug,display_name,is_active,profile_uuid) VALUES (?,?,?,1,?)",
                                  (user, f"profile-{user}", "Profile", str(UUID(int=user))))
            c.exec_driver_sql(
                "INSERT INTO albums (id,album_key,artist,name,release_group_mbid,release_mbid,source,entry_source,"
                "metadata_json,tracklist_json) VALUES (1,'Artist - Album','Artist','Album',?,?,'musicbrainz',"
                "'spotify_sync',?,?)", (GROUP, RELEASE, '{"primary_type":"Album"}', json.dumps(reference())),
            )
            for user, added, origin in ((1, NOW, '{"kind":"manual"}'),
                                       (2, None, '{"kind":"legacy","migration_source_id":1}')):
                c.exec_driver_sql(
                    "INSERT INTO user_albums (id,user_id,album_id,your_tags,rating,notes,added_at_us,initial_origin_json) "
                    "VALUES (?,?,1,'[\"lush\"]',8,'Keep',?,?)", (user, user, added, origin),
                )
            c.exec_driver_sql(
                "INSERT INTO album_listens (id,user_id,album_id,listened_at_us,source,legacy_context_json) "
                "VALUES (10,2,1,?, 'legacy', ?)",
                (NOW - 100_000_000, json.dumps({"original_source": "lastfm", "original_listened_at": "2020", "precision": "year"})),
            )
        with self.sessions() as s, listening_write(s):
            self.source_id = IngestionSourceRepository(s).create(
                1, provider="spotify", kind="import", transport="upload", now_us=NOW,
            ).id
            self.plays(s)
            rebuild_affected(s, {(1, self.album_id)}, NOW + 100_000_000)
            ListeningLibraryRepository(s, 1).manual_listen(self.album_id, listened_at_us=NOW, now_us=NOW)

    def snapshot(self):
        with self.engine.connect() as c:
            return {table: [dict(row) for row in c.exec_driver_sql(f'SELECT * FROM "{table}" ORDER BY 1,2').mappings()]
                    for table in ("albums", "user_albums", "album_listens", "song_events", "submitted_metadata",
                                  "album_attempts", "attempt_events", "ingestion_sources")}

    def test_upgrade_preserves_history_and_reinstalls_guards(self):
        before = self.snapshot()
        initialize_database(self.engine)
        after = self.snapshot()
        for table, rows in before.items():
            removed = {"source", "entry_source"} if table == "albums" else {"initial_origin_json"} if table == "user_albums" else set()
            self.assertEqual(after[table], [{key: value for key, value in row.items() if key not in removed} for row in rows])
        initialize_database(self.engine)
        self.assertEqual(self.snapshot(), after)
        self.assertNotIn("source", {column["name"] for column in inspect(self.engine).get_columns("albums")})
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("PRAGMA integrity_check").scalar(), "ok")
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
        for sql, message in (
            ("UPDATE user_albums SET added_at_us=1 WHERE id=1", "library identity"),
            ("UPDATE user_albums SET user_id=2 WHERE id=1", "library identity"),
            ("UPDATE albums SET release_group_mbid=NULL WHERE id=1", "shared album cannot be reassigned"),
            ("UPDATE album_listens SET listened_at_us=0 WHERE source='automatic'", "automatic listen is immutable"),
            ("INSERT INTO user_albums (user_id,album_id,your_tags) VALUES (1,1,'[]')", "requires an addition time"),
        ):
            with self.subTest(sql=sql), self.assertRaisesRegex(IntegrityError, message), self.engine.begin() as c:
                c.exec_driver_sql(sql)
        with self.engine.begin() as c:
            c.exec_driver_sql("INSERT INTO albums (id,owner_user_id,album_key,artist,name,metadata_json) "
                              "VALUES (2,2,'Private','Artist','Private','{}')")
        with self.assertRaisesRegex(IntegrityError, "private album belongs to another profile"), self.engine.begin() as c:
            c.exec_driver_sql("INSERT INTO user_albums (user_id,album_id,your_tags,added_at_us) VALUES (1,2,'[]',1)")
        with self.sessions() as s:
            record = ListeningLibraryRepository(s, 1).record(1)
            self.assertEqual({tuple(listen["origins"]) for listen in record["listens"]},
                             {("manual",), ("spotify_import",)})
            legacy = ListeningLibraryRepository(s, 2).record(1)["listens"][0]
            self.assertEqual((legacy["listened_at"], legacy["origins"]), ("2020", ["lastfm_import"]))

    def test_failed_table_rebuild_rolls_back_and_can_retry(self):
        before = self.snapshot()
        with patch.object(BatchOperations, "drop_constraint", side_effect=RuntimeError("injected rebuild failure")):
            with self.assertRaisesRegex(RuntimeError, "injected rebuild failure"):
                initialize_database(self.engine)
        self.assertEqual(self.snapshot(), before)
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(), "0005")
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
        initialize_database(self.engine)
