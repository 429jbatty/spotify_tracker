import json
import collections
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from alembic import command
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from backend.app.database.engine import get_engine
from backend.app.database.migration_runtime import alembic_config
from backend.app.database.schema import initialize_database
from tests.listening_persistence_fixture import GROUP, NOW, RELEASE, upgrade


class ListeningMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.engine = get_engine("sqlite:///" + str(Path(self.temp.name) / "test.sqlite")); self.addCleanup(self.engine.dispose)

    def populate(self):
        upgrade(self.engine, "0004")
        payloads = []
        for index in (1, 2):
            payloads.append({"ts": f"2026-12-01T00:00:0{index}Z", "master_metadata_track_name": f"Song {index}",
                             "master_metadata_album_artist_name": "Artist", "master_metadata_album_album_name": "Album",
                             "ms_played": 180000, "reason_end": "trackdone"})
        with self.engine.begin() as c:
            for user in (1, 2):
                c.exec_driver_sql("INSERT INTO users (id,slug,display_name,is_active,spotify_sync_enabled,profile_uuid) VALUES (?,?,?,1,0,?)",
                                  (user, f"p{user}", "Fixture", str(UUID(int=user))))
            c.exec_driver_sql("INSERT INTO albums (id,album_key,artist,name,release_group_mbid,release_mbid,source,entry_source,metadata_json) VALUES (1,'Artist - Album','Artist','Album',?,?,'musicbrainz','manual','{}')", (GROUP, RELEASE))
            c.exec_driver_sql("INSERT INTO albums (id,album_key,artist,name,source,entry_source,metadata_json) VALUES (2,'Unknown','Owner','Unknown','manual','manual','{}')")
            c.exec_driver_sql("INSERT INTO user_albums (id,user_id,album_id,your_tags,rating,notes) VALUES (1,1,1,'[]',4,'Keep'),(2,2,2,'[]',NULL,NULL)")
            c.exec_driver_sql("INSERT INTO album_listens (id,user_id,album_id,listened_at,source) VALUES (1,1,1,'2026-12-01T00:00:02Z','musicbrainz'),(2,2,2,'2026-11-30','manual')")
            c.exec_driver_sql("INSERT INTO import_sessions (id,user_id,source,status,started_at,completed_at,summary_json) VALUES (1,1,'spotify_import','completed','2026-12-01T00:00:00Z','2026-12-02T00:00:00Z','{}')")
            for index, payload in enumerate([*payloads, {**payloads[0], "incognito_mode": True}, payloads[0]], 1):
                c.exec_driver_sql("INSERT INTO spotify_streaming_events (id,user_id,import_session_id,event_fingerprint,source_file,source_index,played_at,ms_played,track_name,artist_name,raw_payload) VALUES (?,1,1,?,'audio.json',?,?,180000,?,'Artist',?)",
                                  (index, f"old-{index}", index, payload["ts"], payload["master_metadata_track_name"], json.dumps(payload)))
            c.exec_driver_sql("INSERT INTO imported_listening_events (id,user_id,import_session_id,album_id,source,event_fingerprint,listened_at,artist,album,track,match_status,raw_payload) VALUES (1,1,1,1,'spotify_import','candidate','2026-12-01T00:00:02Z','Artist','Album','2 unique tracks','processed_album_listen',?)",
                              (json.dumps({"_spotify_streaming_event_ids": [1, 2]}),))
            c.exec_driver_sql("INSERT INTO albums_in_progress (id,user_id,spotify_album_id,album_name,artist,total_tracks,played_tracks,first_played,last_played) VALUES (1,1,'provider-id','Album','Artist',10,'[\"track\"]','2026-12-01T00:00:01Z','2026-12-01T00:00:02Z')")
            c.exec_driver_sql("INSERT INTO user_app_state (user_id,key,value) VALUES (1,'last_checked','cursor'),(2,'keep','value')")

    def test_populated_conversion_preserves_legacy_and_does_not_turn_candidates_into_songs(self):
        self.populate(); upgrade(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM song_events").scalar(), 2)
            self.assertEqual(c.exec_driver_sql("SELECT sum(excluded_from_completion) FROM song_events").scalar(), 2)
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM submitted_metadata").scalar(), 2)
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM album_attempts").scalar(), 0)
            history = c.exec_driver_sql("SELECT id,user_id,album_id,source,attempt_id,legacy_context_json FROM album_listens ORDER BY id").all()
            self.assertEqual([r[:5] for r in history], [(1, 1, 1, "legacy", None), (2, 2, 2, "legacy", None)])
            self.assertEqual(json.loads(history[1][5])["precision"], "date")
            self.assertEqual(c.exec_driver_sql("SELECT owner_user_id FROM albums WHERE id=2").scalar(), 2)
            receipt = c.exec_driver_sql("SELECT receipt_json FROM ingestion_sources WHERE provider='albumary_legacy' AND user_id=1").scalar()
            self.assertEqual(len(json.loads(receipt)["legacy_partials"]), 1)
            private_guard = c.exec_driver_sql("SELECT receipt_json FROM ingestion_sources WHERE provider='albumary_legacy' AND user_id=2").scalar()
            self.assertEqual(json.loads(private_guard)["legacy_guard"]["anchors"][0]["reported_album"], "Unknown")
            self.assertEqual(c.exec_driver_sql("SELECT key FROM user_app_state").scalars().all(), ["keep"])
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
            names = inspect(c).get_table_names()
            self.assertNotIn("imported_listening_events", names); self.assertNotIn("spotify_streaming_events", names)
        upgrade(self.engine)
        initialize_database(self.engine)

    def test_source_cleanup_preserves_0005_data_and_guards(self):
        self.populate()
        upgrade(self.engine, "0005")

        def snapshot():
            result = {}
            with self.engine.connect() as c:
                for table in inspect(c).get_table_names():
                    if table == "alembic_version":
                        continue
                    removed = {"source", "entry_source"} if table == "albums" else set()
                    if table == "user_albums":
                        removed = {"initial_origin_json"}
                    rows = c.exec_driver_sql(f'SELECT * FROM "{table}" ORDER BY 1').mappings()
                    result[table] = [{key: value for key, value in row.items() if key not in removed} for row in rows]
            return result

        with self.engine.connect() as c:
            guards = dict(c.exec_driver_sql("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                           "AND name!='listening_membership_origin'").all())
        before = snapshot()
        before["product_events"] = []
        before["release_tracklists"] = []
        for state in before["google_oauth_states"]:
            state["visitor_id"] = None
        initialize_database(self.engine)
        self.assertEqual(snapshot(), before)
        initialize_database(self.engine)
        self.assertEqual(snapshot(), before)
        for table, removed in (("albums", {"source", "entry_source"}), ("user_albums", {"initial_origin_json"})):
            self.assertTrue(removed.isdisjoint(column["name"] for column in inspect(self.engine).get_columns(table)))
        with self.engine.connect() as c:
            current = dict(c.exec_driver_sql("SELECT name,sql FROM sqlite_master WHERE type='trigger'").all())
            self.assertTrue(guards.items() <= current.items())
            self.assertEqual(c.exec_driver_sql("PRAGMA integrity_check").scalar(), "ok")
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
        for sql, message in (("UPDATE user_albums SET added_at_us=1 WHERE id=1", "library identity"),
                             ("INSERT INTO user_albums (user_id,album_id,your_tags) VALUES (1,1,'[]')", "requires an addition time")):
            with self.subTest(sql=sql), self.assertRaisesRegex(IntegrityError, message), self.engine.begin() as c:
                c.exec_driver_sql(sql)

    def test_current_alembic_environment_acknowledges_the_supported_schema(self):
        self.populate()
        upgrade(self.engine, allow=False)
        with self.engine.connect() as connection:
            self.assertEqual(connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(),
                             ScriptDirectory.from_config(alembic_config()).get_current_head())
            self.assertEqual(connection.exec_driver_sql("SELECT count(*) FROM album_listens").scalar(), 2)
            self.assertEqual(connection.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

    def test_failed_copy_leaves_source_revision_and_data_intact(self):
        self.populate()
        with patch("backend.app.database.migrations.listening_v1.upgrade.convert", side_effect=RuntimeError("injected copy failure")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                upgrade(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(), "0004")
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM spotify_streaming_events").scalar(), 4)
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM album_listens").scalar(), 2)
            self.assertNotIn("song_events", inspect(c).get_table_names())
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_keys").scalar(), 1)
            self.assertEqual(c.exec_driver_sql("PRAGMA foreign_key_check").all(), [])

    def test_cross_profile_legacy_candidate_is_rejected_without_partial_conversion(self):
        self.populate()
        with self.engine.begin() as c:
            c.exec_driver_sql("UPDATE imported_listening_events SET user_id=2 WHERE id=1")
        with self.assertRaisesRegex(ValueError, "cross profile"):
            upgrade(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(), "0004")
            self.assertNotIn("song_events", inspect(c).get_table_names())

    def test_candidate_receipt_owner_and_provider_are_validated_without_raw_links(self):
        self.populate()
        for changed in ("user_id=2", "source='lastfm'"):
            with self.subTest(changed=changed):
                with self.engine.begin() as c:
                    c.exec_driver_sql("UPDATE imported_listening_events SET user_id=1,source='spotify_import',raw_payload='{\"_spotify_streaming_event_ids\":[]}'")
                    c.exec_driver_sql("UPDATE imported_listening_events SET " + changed)
                from one_time_scripts.listening_migration.preflight import _candidates
                with sqlite3.connect(self.engine.url.database) as source:
                    source.row_factory = sqlite3.Row
                    errors = []
                    _candidates(source, collections.Counter(), io.StringIO(),
                                lambda table, row, message: errors.append(message), collections.defaultdict(list))
                    self.assertIn("missing or cross-profile/provider receipt", errors)
                with self.assertRaisesRegex(ValueError, "receipt"):
                    upgrade(self.engine)
                with self.engine.connect() as c:
                    self.assertEqual(c.exec_driver_sql("SELECT version_num FROM alembic_version").scalar(), "0004")
                    self.assertNotIn("song_events", inspect(c).get_table_names())

    def test_older_lastfm_receipt_wins_cross_feed_playback_identity(self):
        self.populate()
        with self.engine.connect() as c:
            c.exec_driver_sql("PRAGMA foreign_keys=OFF"); c.commit()
            with c.begin():
                c.exec_driver_sql("UPDATE import_sessions SET id=2 WHERE id=1")
                c.exec_driver_sql("UPDATE spotify_streaming_events SET import_session_id=2")
                c.exec_driver_sql("UPDATE imported_listening_events SET import_session_id=2")
                c.exec_driver_sql("INSERT INTO import_sessions (id,user_id,source,source_user_id,status,started_at,completed_at,summary_json) VALUES (1,1,'lastfm','fixture-account','completed','2026-12-01T00:00:00Z','2026-12-02T00:00:00Z','{}')")
                c.exec_driver_sql("INSERT INTO imported_listening_events (id,user_id,import_session_id,album_id,source,source_user_id,event_fingerprint,listened_at,artist,album,track,match_status,raw_payload) VALUES (2,1,1,1,'lastfm','fixture-account','lf-key','2026-12-01T00:00:01Z','Artist','Album','Song 1','processed_album_listen',?)",
                                  (json.dumps({"name": "Song 1", "artist": {"#text": "Artist"}, "album": {"#text": "Album"}}),))
            c.exec_driver_sql("PRAGMA foreign_keys=ON"); c.commit()
        upgrade(self.engine)
        with self.engine.connect() as c:
            self.assertEqual(c.exec_driver_sql("SELECT count(*) FROM song_events").scalar(), 2)
            first = c.exec_driver_sql("SELECT ingestion_source_id,original_report_json FROM song_events ORDER BY listened_at_us LIMIT 1").first()
            self.assertEqual(first[0], 1)
            self.assertEqual(json.loads(first[1])["migration"]["source_format"], "lastfm")

    def test_each_supported_existing_revision_preserves_populated_history(self):
        for revision in ("0001", "0002", "0003", "0004"):
            with self.subTest(revision=revision):
                engine = get_engine("sqlite:///" + str(Path(self.temp.name) / (revision + ".sqlite")))
                try:
                    upgrade(engine, revision)
                    identity = str(UUID(int=901))
                    with engine.begin() as c:
                        cols = "id,slug,display_name,is_active,spotify_sync_enabled"
                        vals = "1,'fixture','Fixture',1,0"
                        if revision != "0001":
                            cols += ",profile_uuid"; vals += ",?"
                        c.exec_driver_sql(f"INSERT INTO users ({cols}) VALUES ({vals})", (identity,) if revision != "0001" else ())
                        c.exec_driver_sql("INSERT INTO albums (id,album_key,artist,name,release_group_mbid,source,entry_source,metadata_json) VALUES (1,'Album','Artist','Album',?,'musicbrainz','manual','{}')", (GROUP,))
                        c.exec_driver_sql("INSERT INTO user_albums (id,user_id,album_id,your_tags) VALUES (1,1,1,'[]')")
                        c.exec_driver_sql("INSERT INTO album_listens (id,user_id,album_id,listened_at,source) VALUES (1,1,1,'2026-01-01','manual')")
                    upgrade(engine)
                    with engine.connect() as c:
                        self.assertEqual(c.exec_driver_sql("SELECT id,user_id,album_id,source FROM album_listens").all(), [(1, 1, 1, "legacy")])
                        if revision != "0001":
                            self.assertEqual(c.exec_driver_sql("SELECT profile_uuid FROM users").scalar(), identity)
                        self.assertEqual(c.exec_driver_sql("PRAGMA foreign_key_check").all(), [])
                finally:
                    engine.dispose()


if __name__ == "__main__":
    unittest.main()
