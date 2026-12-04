"""Frozen helpers for private per-profile migration evidence."""

import json
from collections import defaultdict

from .policy import legacy_guard, legacy_time

TRACKING_KEYS = {"last_checked", "spotify_tracking_account", "spotify_tracking_generation", "spotify_tracking_cursor"}


def rows(connection, table):
    return connection.exec_driver_sql(f'SELECT * FROM "{table}" ORDER BY id').mappings().all()


def objects(value):
    result = json.loads(value) if isinstance(value, str) else value
    if not isinstance(result, dict):
        raise ValueError("Legacy metadata is not an object; run preflight")
    return result


def time_us(value):
    return legacy_time(value)[0]


def collect(connection, now_us):
    profiles = rows(connection, "users")
    receipts = rows(connection, "import_sessions")
    candidates = rows(connection, "imported_listening_events")
    listens = rows(connection, "_legacy_album_listens_v1")
    partials = rows(connection, "albums_in_progress")
    by_user = {r["id"]: {"legacy_guard": {"version": 1, "anchors": []}, "legacy_partials": [],
                         "legacy_tracking_state": [], "captured_at_us": now_us} for r in profiles}
    protected = set()
    raw_owners = dict(connection.exec_driver_sql("SELECT id,user_id FROM spotify_streaming_events").all())
    albums = {row["id"]: row for row in rows(connection, "_legacy_albums_v1")}
    for row in listens:
        lower, upper = legacy_guard(row["listened_at"])
        album = albums[row["album_id"]]
        by_user[row["user_id"]]["legacy_guard"]["anchors"].append({
            "legacy_listen_id": row["id"], "album_id": row["album_id"], "original_time": row["listened_at"],
            "release_group_mbid": album["release_group_mbid"], "reported_artist": album["artist"],
            "reported_album": album["name"],
            "lower_us": lower, "upper_us": upper})
    receipt_by_id = {r["id"]: r for r in receipts}
    for row in candidates:
        if row["import_session_id"] is not None:
            receipt = receipt_by_id.get(row["import_session_id"])
            if receipt is None or receipt["user_id"] != row["user_id"] or receipt["source"] != row["source"]:
                raise ValueError("Legacy candidate receipt has cross profile or provider ownership; run preflight")
        payload = objects(row["raw_payload"])
        processed = row["match_status"] in ("processed_album_listen", "duplicate_listen", "resolved")
        refs = payload.get("_spotify_streaming_event_ids")
        if row["source"] == "spotify_import":
            if not isinstance(refs, list):
                raise ValueError("Unrecognized Spotify candidate; run preflight")
            if any(not isinstance(ref, int) or isinstance(ref, bool) or raw_owners.get(ref) != row["user_id"] for ref in refs):
                raise ValueError("Legacy candidate raw references cross profile ownership or are missing")
            if processed:
                protected.update(refs)
        if processed:
            lower, upper = legacy_guard(row["listened_at"])
            by_user[row["user_id"]]["legacy_guard"]["anchors"].append({
                "legacy_candidate_id": row["id"], "album_id": row["album_id"],
                "provider_album_id": payload.get("_spotify_album_id"),
                "reported_artist": row["artist"], "reported_album": row["album"],
                "lower_us": lower, "upper_us": upper})
    for row in partials:
        by_user[row["user_id"]]["legacy_partials"].append(dict(row))
    for row in rows(connection, "user_app_state"):
        if row["key"] in TRACKING_KEYS:
            by_user[row["user_id"]]["legacy_tracking_state"].append(dict(row))
    next_id = max([r["id"] for r in receipts], default=0) + 1
    internal_ids = {r["id"]: next_id + index for index, r in enumerate(profiles)}
    return {"profiles": profiles, "receipts": receipts, "candidates": candidates, "listens": listens,
            "by_user": by_user, "protected_spotify": protected, "internal_ids": internal_ids,
            "now_us": now_us, "raw_map": {}, "lastfm_map": {}, "diagnostics": defaultdict(list)}
