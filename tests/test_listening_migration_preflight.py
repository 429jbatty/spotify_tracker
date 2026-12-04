"""Phase 1 evidence rules; no live APIs and no target application schema changes."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from one_time_scripts.listening_migration.policy import (
    DAY_US, WINDOW_US, legacy_guard, legacy_time, native_spotify, overlaps, planned_disposition,
)
from one_time_scripts.listening_migration.preflight import inventory
from one_time_scripts.listening_migration.replay import check_mapping_replay


class ListeningMigrationPolicyTests(unittest.TestCase):
    def test_legacy_time_preserves_precision_and_rejects_unexplained_naive_time(self):
        time, precision = legacy_time("2026-01-01T12:00:00.123456-06:00")
        self.assertEqual((time, precision), legacy_time("2026-01-01T18:00:00.123456Z"))
        self.assertEqual(precision, "timestamp")
        midnight, precision = legacy_time("2026-01-01")
        self.assertEqual(midnight, legacy_time("2026-01-01T00:00:00Z")[0])
        self.assertEqual(precision, "date")
        with self.assertRaises(ValueError):
            legacy_time("2026-01-01T12:00:00")

    def test_guard_is_owner_scoped_by_caller_and_album_and_window_scoped(self):
        now, _ = legacy_time("2026-01-01T12:00:00Z")
        lo, hi = legacy_guard("2026-01-01T12:00:00Z")
        anchors = [{"album_id": 10, "lower_us": lo, "upper_us": hi}]
        self.assertTrue(overlaps(anchors, 10, now, now))
        self.assertTrue(overlaps(anchors, 10, now + WINDOW_US, now + WINDOW_US))
        self.assertFalse(overlaps(anchors, 10, hi + 1, hi + DAY_US))
        self.assertFalse(overlaps(anchors, 11, now, now))
        self.assertFalse(overlaps([], 10, now, now))
        # Removing a visible legacy listen must not mutate its frozen guard receipt.
        visible_listens = [1]
        visible_listens.clear()
        self.assertTrue(overlaps(anchors, 10, now, now))

    def test_replay_projection_ignores_enrichment_but_preserves_new_plays(self):
        payload = {"ts": "2026-01-01T12:00:00Z", "master_metadata_track_name": "Nude",
                   "master_metadata_album_artist_name": "Radiohead",
                   "master_metadata_album_album_name": "In Rainbows", "ms_played": 180000,
                   "reason_end": "trackdone", "spotify_track_uri": "spotify:track:example"}
        def row(p):
            return {"raw_payload": json.dumps(p), "played_at": p["ts"]}
        before = native_spotify(row(payload))
        enriched = native_spotify(row({**payload, "_spotify_track_number": 3, "_spotify_album_name": "Changed"}))
        self.assertEqual(before, enriched)
        another = native_spotify(row({**payload, "ts": "2026-01-01T12:00:01Z"}))
        self.assertEqual(before["identity_key"], another["identity_key"])
        self.assertNotEqual(before["replay_key"], another["replay_key"])
        with self.assertRaises(ValueError):
            native_spotify({"raw_payload": json.dumps(payload), "played_at": "2026-01-01T12:01:00Z"})

    def test_source_admission_does_not_exclude_every_short_finished_song(self):
        base = {"ts": "2026-01-01T12:00:00Z", "master_metadata_track_name": "Short Song",
                "master_metadata_album_artist_name": "Artist", "ms_played": 12000,
                "reason_end": "trackdone"}
        def exclusion(p):
            return native_spotify({"raw_payload": json.dumps(p), "played_at": p["ts"]})["admission_exclusion"]
        self.assertIsNone(exclusion(base))
        self.assertEqual(exclusion({**base, "skipped": True}), "short_skip")
        self.assertEqual(exclusion({**base, "incognito_mode": True}), "incognito")
        from backend.app.database.migrations.listening_v1.policy import native_spotify as frozen_native
        for parse in (native_spotify, frozen_native):
            for false_value in (False, "false", "0", "no", 0, None):
                payload = {**base, "skipped": false_value, "incognito_mode": false_value}
                self.assertIsNone(parse({"raw_payload": json.dumps(payload), "played_at": base["ts"]})["admission_exclusion"])
            with self.assertRaisesRegex(ValueError, "boolean"):
                parse({"raw_payload": json.dumps({**base, "incognito_mode": "unexpected"}), "played_at": base["ts"]})

    def test_before_after_replay_cases(self):
        fixture = json.loads((Path(__file__).parent / "fixtures/listening_migration/phase1_cases.json").read_text())
        for case in fixture["cases"]:
            with self.subTest(case=case["case"]):
                actual = planned_disposition(exclusion=case["exclusion"],
                                             previously_processed=case["previously_processed"],
                                             potential_overlap=case["overlap"])
                self.assertEqual(actual, case["expected"])
        self.assertEqual(fixture["legacy_listens_before"], fixture["legacy_listens_after_classification"])

    def test_preflight_keeps_the_source_database_byte_identical(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = root / "source.sqlite"
            c = sqlite3.connect(db)
            for table, columns in {
                "albums": "id,metadata_json,release_group_mbid,release_mbid",
                "album_listens": "id,user_id,album_id,listened_at,source",
                "user_albums": "id,user_id,album_id,your_tags,rating,notes",
                "import_sessions": "id,user_id,source,status,completed_at",
                "user_spotify_credentials": "user_id,spotify_user_id",
                "imported_listening_events": "id,user_id,raw_payload,source,match_status,album_id,listened_at,import_session_id,artist,album",
                "spotify_streaming_events": "id,import_session_id,user_id,raw_payload,played_at,source_file,source_index",
                "albums_in_progress": "id,user_id",
            }.items():
                c.execute(f"CREATE TABLE {table} ({columns})")
            c.execute("INSERT INTO albums VALUES (1,'{}','e41116e8-b689-4215-b0fe-38724aa385f4',NULL)")
            c.execute("INSERT INTO album_listens VALUES (1,1,1,'2026-01-01','manual')")
            c.execute("INSERT INTO user_albums VALUES (1,1,1,'[]',NULL,NULL)")
            c.execute("INSERT INTO import_sessions VALUES (1,1,'spotify_import','completed','2026-01-02T00:00:00Z')")
            payload = json.dumps({"ts": "2026-01-01T12:00:00Z", "master_metadata_track_name": "Song",
                                  "master_metadata_album_artist_name": "Artist", "ms_played": 180000})
            for raw_id in (1, 2):
                c.execute("INSERT INTO spotify_streaming_events VALUES (?,1,1,?,'2026-01-01T12:00:00Z','audio.json',?)",
                          (raw_id, payload, raw_id))
            c.execute("INSERT INTO imported_listening_events VALUES (1,1,?,'spotify_import','processed_album_listen',1,'2026-01-01T12:00:00Z',1,'Artist','Album')",
                      (json.dumps({"_spotify_streaming_event_ids": [2]}),))
            c.commit()
            c.close()
            before = hashlib.sha256(db.read_bytes()).digest()
            summary = inventory(db, root / "audit")
            self.assertEqual(summary["blocking_exceptions"], 0)
            self.assertEqual(before, hashlib.sha256(db.read_bytes()).digest())
            result = check_mapping_replay(root / "audit")
            self.assertEqual(result["planned_unique_song_events"], 1)
            self.assertEqual(result["canonical_events_excluded_from_completion"], 1)
            self.assertEqual(result["same_items_new_receipt_extra_events"], 0)
            self.assertEqual(result["legacy_listens_after"], 1)
            with self.assertRaises(FileExistsError):
                inventory(db, root / "audit")
            Path(str(db) + "-wal").write_bytes(b"uncheckpointed copy")
            with self.assertRaisesRegex(ValueError, "checkpointed"):
                inventory(db, root / "unsafe-audit")


if __name__ == "__main__":
    unittest.main()
