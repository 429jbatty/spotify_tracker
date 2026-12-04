"""Inventory a frozen backup and emit private crosswalks, without changing SQLite."""

import collections
import json
import sqlite3
from pathlib import Path
from uuid import UUID

from .policy import digest, legacy_guard, legacy_time, native_spotify, overlaps, planned_disposition


def write_line(stream, value):
    stream.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")


def valid_uuid(value):
    try:
        return str(UUID(value)) == value.lower()
    except (ValueError, TypeError, AttributeError):
        return False


def inventory(database: Path, output: Path):
    wal = Path(str(database) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise ValueError("Use a checkpointed single-file SQLite backup, not a WAL-dependent copy")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    c = sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA temp_store=MEMORY")
    c.execute("PRAGMA cache_size=-16384")
    try:
        return _inventory(c, output)
    finally:
        c.close()


def _inventory(c, output):
    summary = {"mode": "read-only planning; no target schema or runtime changes",
               "counters": {}, "blocking_exceptions": 0}
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    summary["revision"] = c.execute("SELECT version_num FROM alembic_version").fetchone()[0] if "alembic_version" in tables else "unversioned"
    summary["quick_check"] = [r[0] for r in c.execute("PRAGMA quick_check")]
    summary["fk_violations"] = len(c.execute("PRAGMA foreign_key_check").fetchall())
    summary["table_counts"] = {t: c.execute('SELECT count(*) FROM "' + t + '"').fetchone()[0]
                               for t in tables if not t.startswith("sqlite_")}
    summary["by_profile"] = {
        t: dict(c.execute('SELECT user_id,count(*) FROM "' + t + '" GROUP BY user_id'))
        for t in ("album_listens", "user_albums", "import_sessions", "spotify_streaming_events",
                  "imported_listening_events", "albums_in_progress")
    }
    counts = collections.Counter()
    with (output / "crosswalk.jsonl").open("w") as manifest, (output / "exceptions.jsonl").open("w") as errors:
        def error(table, row, reason):
            counts["blocking_exceptions"] += 1
            write_line(errors, {"table": table, "old_id": row["id"],
                                "user_id": row["user_id"] if "user_id" in row.keys() else None,
                                "reason": reason})

        _catalog(c, counts, manifest, error)
        anchors = collections.defaultdict(list)
        listen_fingerprints = []
        for row in c.execute("SELECT * FROM album_listens ORDER BY id"):
            try:
                micros, precision = legacy_time(row["listened_at"])
                lo, hi = legacy_guard(row["listened_at"])
            except (ValueError, TypeError):
                error("album_listens", row, "time requires explicit disposition")
                continue
            if not c.execute("SELECT 1 FROM user_albums WHERE user_id=? AND album_id=?",
                             (row["user_id"], row["album_id"])).fetchone():
                error("album_listens", row, "missing owner membership")
            anchors[row["user_id"]].append({"listen_id": row["id"], "album_id": row["album_id"],
                                            "lower_us": lo, "upper_us": hi})
            write_line(manifest, {"from": "album_listens", "old_id": row["id"], "to": "album_listens",
                                  "user_id": row["user_id"], "album_id": row["album_id"],
                                  "source": "legacy", "attempt_id": None, "listened_at_us": micros,
                                  "legacy_context_json": {"original_listened_at": row["listened_at"],
                                                          "original_source": row["source"], "precision": precision}})
            listen_fingerprints.append(tuple(row))
            counts["legacy_listens"] += 1
            counts["legacy_time_" + precision] += 1
        for user_id, values in anchors.items():
            write_line(manifest, {"from": "legacy_history", "user_id": user_id,
                                  "to": "ingestion_sources.receipt_json.legacy_guard", "anchors": values})
        summary["preserved_listen_fingerprint"] = digest(listen_fingerprints)
        _members_and_sources(c, counts, manifest, error)
        protected, candidate_albums = _candidates(c, counts, manifest, error, anchors)
        _events(c, counts, manifest, error, anchors, protected, candidate_albums)
        for row in c.execute("SELECT * FROM albums_in_progress ORDER BY id"):
            available = c.execute("SELECT count(*) FROM spotify_streaming_events WHERE user_id=? AND julianday(played_at) BETWEEN julianday(?) AND julianday(?)",
                                  (row["user_id"], row["first_played"], row["last_played"])).fetchone()[0]
            write_line(manifest, {"from": "albums_in_progress", "old_id": row["id"], "user_id": row["user_id"],
                                  "to": "protected migration archive", "available_raw_events_in_interval": available,
                                  "disposition": "archive_and_reset"})
            counts["old_partials"] += 1
            counts["partials_with_saved_events"] += bool(available)
    summary["counters"] = dict(counts)
    summary["blocking_exceptions"] = counts["blocking_exceptions"]
    (output / "summary.json").write_text(json.dumps(summary, indent=2))
    return summary


def _catalog(c, counts, manifest, error):
    for row in c.execute("SELECT * FROM albums ORDER BY id"):
        group = row["release_group_mbid"]
        owners = [x[0] for x in c.execute("SELECT user_id FROM user_albums WHERE album_id=? ORDER BY user_id", (row["id"],))]
        if group and not valid_uuid(group):
            error("albums", row, "invalid group UUID")
        if not group and len(owners) != 1:
            error("albums", row, "private album requires owner allocation or archive disposition")
        meta = json.loads(row["metadata_json"])
        release = row["release_mbid"]
        counts["shared_albums" if group else "private_albums"] += 1
        counts["missing_release_id"] += not bool(release)
        if release and not valid_uuid(release):
            error("albums", row, "invalid release UUID")
        old_list = meta.get("tracklist") or []
        positions = [t.get("position") for t in old_list]
        counts["flattened_lists_with_repeated_positions"] += len(positions) != len(set(map(str, positions)))
        write_line(manifest, {"from": "albums", "old_id": row["id"], "to": "albums", "target_id": row["id"],
                              "owner_user_id": owners[0] if not group and owners else None,
                              "release_group_mbid": group, "release_mbid": release,
                              "tracklist_json": None, "legacy_metadata": "preserve byte-for-byte; fetch media structure lazily"})


def _members_and_sources(c, counts, manifest, error):
    for row in c.execute("SELECT * FROM user_albums ORDER BY id"):
        write_line(manifest, {"from": "user_albums", "old_id": row["id"], "to": "user_albums",
                              "target_id": row["id"], "user_id": row["user_id"], "album_id": row["album_id"],
                              "added_at_us": None, "initial_origin_json": {"kind": "legacy"},
                              "feedback_fingerprint": digest([row["your_tags"], row["rating"], row["notes"]])})
        counts["legacy_memberships_unknown_added_at"] += 1
    for row in c.execute("SELECT * FROM import_sessions ORDER BY id"):
        if row["source"] not in ("spotify_import", "lastfm"):
            error("import_sessions", row, "unsupported legacy provider")
        if row["status"] not in ("completed", "failed") or not row["completed_at"]:
            error("import_sessions", row, "receipt requires explicit phase/terminal time mapping")
        write_line(manifest, {"from": "import_sessions", "old_id": row["id"], "user_id": row["user_id"],
                              "to": "ingestion_sources", "target_id": row["id"], "kind": "import",
                              "transport": "upload" if row["source"] == "spotify_import" else "poll",
                              "retain": "receipt, summary, logs, duplicate links, artifact provenance"})
        counts["import_receipts"] += 1
    for row in c.execute("SELECT user_id,spotify_user_id FROM user_spotify_credentials ORDER BY user_id"):
        known = bool(row["spotify_user_id"] and row["spotify_user_id"].strip())
        if not known:
            error("user_spotify_credentials", {"id": row["user_id"]}, "missing provider account identity")
        write_line(manifest, {"from": "user_spotify_credentials", "user_id": row["user_id"],
                              "to": "ingestion_sources", "kind": "connection", "account_known": known,
                              "checkpoint": "cutover time after account verification; archive unbound last_checked"})
        counts["spotify_connections"] += 1


def _candidates(c, counts, manifest, error, anchors):
    protected, candidate_albums = set(), collections.defaultdict(set)
    raw_owners = dict(c.execute("SELECT id,user_id FROM spotify_streaming_events"))
    receipts = {row["id"]: row for row in c.execute("SELECT * FROM import_sessions")}
    for row in c.execute("SELECT * FROM imported_listening_events ORDER BY id"):
        if row["import_session_id"] is not None:
            receipt = receipts.get(row["import_session_id"])
            if receipt is None or receipt["user_id"] != row["user_id"] or receipt["source"] != row["source"]:
                error("imported_listening_events", row, "missing or cross-profile/provider receipt")
        payload = json.loads(row["raw_payload"])
        refs = payload.get("_spotify_streaming_event_ids")
        if row["source"] != "spotify_import" or not isinstance(refs, list):
            error("imported_listening_events", row, "not a recognized derived candidate; source-specific mapping required")
            continue
        if any(not isinstance(ref, int) or isinstance(ref, bool)
               or raw_owners.get(ref) != row["user_id"] for ref in refs):
            error("imported_listening_events", row, "missing or cross-profile referenced raw event")
        previous = row["match_status"] in ("processed_album_listen", "duplicate_listen")
        if previous:
            protected.update(refs)
            micros, _ = legacy_time(row["listened_at"])
            anchor = {"candidate_id": row["id"], "album_id": row["album_id"],
                      "provider_album_id": payload.get("_spotify_album_id"),
                      "reported_artist": row["artist"], "reported_album": row["album"],
                      "lower_us": micros - 172_800_000_000, "upper_us": micros + 172_800_000_000}
            anchors[row["user_id"]].append(anchor)
            write_line(manifest, {"from": "previously_processed_candidate", "user_id": row["user_id"],
                                  "to": "ingestion_sources.receipt_json.legacy_guard", "anchor": anchor})
        for ref in refs:
            candidate_albums[ref].add((row["user_id"], row["album_id"]))
        write_line(manifest, {"from": "imported_listening_events", "old_id": row["id"], "user_id": row["user_id"],
                              "to": "receipt legacy diagnostics/review; never a second song event",
                              "ingestion_source_id": row["import_session_id"], "status": row["match_status"],
                              "raw_event_ids": refs, "protect_from_completion": previous,
                              "review": row["match_status"] == "candidate_review"})
        counts["derived_candidates_not_songs"] += 1
        counts["existing_review_candidates"] += row["match_status"] == "candidate_review"
    counts["raw_ids_previously_processed"] = len(protected)
    return protected, candidate_albums


def _events(c, counts, manifest, error, anchors, protected, candidate_albums):
    seen = {}
    for row in c.execute("SELECT * FROM spotify_streaming_events ORDER BY import_session_id,id"):
        try:
            native = native_spotify(row)
        except (ValueError, TypeError, json.JSONDecodeError):
            error("spotify_streaming_events", row, "required native report fields/time require disposition")
            continue
        origin = c.execute("SELECT user_id FROM import_sessions WHERE id=?", (row["import_session_id"],)).fetchone()
        if not origin or origin[0] != row["user_id"]:
            error("spotify_streaming_events", row, "missing or cross-profile origin")
        playback = (row["user_id"], native["time_us"], native["identity_key"])
        admitted = native["admission_exclusion"] is None
        duplicate = admitted and playback in seen
        if admitted:
            seen.setdefault(playback, row["id"])
        hinted = candidate_albums.get(row["id"], set())
        potential = any(user == row["user_id"] and album is not None and overlaps(
            anchors[user], album, native["time_us"], native["time_us"],
        ) for user, album in hinted)
        disposition = planned_disposition(exclusion=native["admission_exclusion"],
                                          previously_processed=row["id"] in protected, potential_overlap=potential)
        counts["raw_" + disposition] += 1
        counts["raw_duplicate_playback_key"] += duplicate
        counts["raw_format_" + native["format"]] += 1
        write_line(manifest, {"from": "spotify_streaming_events", "old_id": row["id"],
                              "to": "song_events" if admitted else "source exclusion diagnostic; not ordinary events",
                              "user_id": row["user_id"], "ingestion_source_id": row["import_session_id"],
                              "item_key": [row["source_file"], row["source_index"]],
                              **native, "disposition": disposition, "duplicate_playback_key": duplicate,
                              "first_old_id": seen.get(playback),
                              "legacy_guard_required_after_album_resolution": admitted and row["id"] not in protected})
