"""Private field fingerprints and post-conversion assertions; never print row values."""

import hashlib
import json
import sqlite3

from backend.app.database.migrations.listening_v1.legacy import TRACKING_KEYS
from backend.app.database.migrations.listening_v1.policy import legacy_time
from backend.app.database.migrations.listening_v1.schema import PRESERVED_TABLES


def fingerprint(connection, table, *, skip_tracking=False):
    columns = [r[1] for r in connection.execute('PRAGMA table_info("' + table + '")')]
    pk = [r[1] for r in sorted(connection.execute('PRAGMA table_info("' + table + '")'), key=lambda r: r[5]) if r[5]]
    digest = hashlib.sha256()
    for row in connection.execute('SELECT * FROM "' + table + '" ORDER BY ' + ','.join('"' + x + '"' for x in (pk or columns))):
        data = dict(zip(columns, row))
        if table == "google_oauth_states" and data.get("visitor_id") is None:
            data.pop("visitor_id", None)  # 0007 adds nullable attribution to existing states.
        if skip_tracking and data["key"] in TRACKING_KEYS:
            continue
        digest.update(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()); digest.update(b"\n")
    return digest.hexdigest()


def capture(path):
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        return {
            "preserved": {t: fingerprint(c, t, skip_tracking=t == "user_app_state") for t in PRESERVED_TABLES},
            "albums": [dict(r) for r in c.execute("SELECT * FROM albums ORDER BY id")],
            "memberships": [dict(r) for r in c.execute("SELECT * FROM user_albums ORDER BY id")],
            "listens": [dict(r) for r in c.execute("SELECT * FROM album_listens ORDER BY id")],
        }


def verify(path, before, expected=None):
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        assert c.execute("SELECT version_num FROM alembic_version").fetchone()[0] in ("0005", "0006", "0007", "0008")
        assert c.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()
        for table, value in before["preserved"].items():
            assert fingerprint(c, table, skip_tracking=table == "user_app_state") == value, "Infrastructure changed: " + table
        for table, key in (("albums", "albums"), ("user_albums", "memberships")):
            actual = {r["id"]: dict(r) for r in c.execute("SELECT * FROM " + table)}
            assert len(actual) == len(before[key])
            for old in before[key]:
                new = actual[old["id"]]
                for col, value in old.items():
                    if table == "albums" and col in ("source", "entry_source") and col not in new:
                        continue  # 0006 deliberately removes album attribution.
                    if col in ("metadata_json", "your_tags"):
                        assert json.loads(value or "[]") == json.loads(new[col]), table + " JSON changed"
                    else:
                        assert value == new[col], table + " field changed: " + col
        actual = {r["id"]: dict(r) for r in c.execute("SELECT * FROM album_listens")}
        assert len(actual) == len(before["listens"])
        for old in before["listens"]:
            row = actual[old["id"]]; context = json.loads(row["legacy_context_json"])
            assert (row["user_id"], row["album_id"], row["source"], row["attempt_id"]) == (old["user_id"], old["album_id"], "legacy", None)
            assert context["original_listened_at"] == old["listened_at"] and context["original_source"] == old["source"]
            assert row["listened_at_us"] == legacy_time(old["listened_at"])[0]
        counts = {name: c.execute("SELECT count(*) FROM " + name).fetchone()[0] for name in
                  ("albums", "user_albums", "album_listens", "song_events", "submitted_metadata", "ingestion_sources", "album_attempts", "attempt_events", "import_session_logs")}
        protected = c.execute("SELECT count(*) FROM song_events WHERE excluded_from_completion=1").fetchone()[0]
        if expected:
            assert counts["album_listens"] == expected["legacy_listens"]
            assert counts["user_albums"] == expected["legacy_memberships"]
            for actual_key, expected_key in (("song_events", "planned_unique_song_events"), ("submitted_metadata", "planned_submitted_identities")):
                assert counts[actual_key] == expected["replay_model"][expected_key], actual_key + " differs from Phase 1"
            assert protected == expected["replay_model"]["canonical_events_excluded_from_completion"]
        assert counts["album_attempts"] == counts["attempt_events"] == 0
        return {"counts": counts, "protected_song_events": protected, "history_and_infrastructure_preserved": True,
                "integrity": "ok", "fk_violations": 0}
