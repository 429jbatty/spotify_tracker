"""Frozen bounded raw-report conversion; does not resolve remote music metadata."""

import json
from heapq import merge
from uuid import uuid4

import sqlalchemy as sa

from .legacy import objects
from .policy import digest, legacy_time, native_spotify


def _lastfm(row):
    if not all(isinstance(row[k], str) and row[k].strip() for k in ("artist", "track")):
        raise ValueError("Legacy Last.fm row lacks a song name; run preflight")
    moment, precision = legacy_time(row["listened_at"])
    if precision != "timestamp":
        raise ValueError("Legacy Last.fm song lacks a timestamp")
    payload = objects(row["raw_payload"])
    native_time = payload.get("date", {}).get("uts") if isinstance(payload.get("date"), dict) else None
    if native_time is not None and int(native_time) * 1_000_000 != moment:
        raise ValueError("Legacy Last.fm native and normalized times disagree")
    fields = [row["track"].lower(), row["artist"].lower(), row["album"].lower() if row["album"] is not None else None, None, None]
    return {"title": row["track"], "artist": row["artist"], "release_name": row["album"],
            "identity_key": digest(fields), "time_us": moment, "source_precision": "second",
            "native_source_time": str(native_time) if native_time is not None else row["listened_at"], "admission_exclusion": None,
            "replay_key": digest(["lastfm-legacy-v1", row["source_user_id"], moment, *fields]), "format": "lastfm"}


def convert(connection, schema, context):
    submissions, events = schema.tables["submitted_metadata"], schema.tables["song_events"]
    identities, playback, replay = {}, {}, {}
    pending_submissions, pending_events, protect_later = [], [], set()
    now = context["now_us"]

    def flush():
        if pending_submissions:
            connection.execute(sa.insert(submissions), pending_submissions)
            pending_submissions.clear()
        if pending_events:
            connection.execute(sa.insert(events), pending_events)
            pending_events.clear()

    def accept(row, native, target_id, source_id, item_key, protected, namespace):
        if native["admission_exclusion"]:
            context[namespace][row["id"]] = None
            return
        key = (row["user_id"], native["time_us"], native["identity_key"])
        replay_key = (row["user_id"], native["replay_key"])
        existing = playback.get(key) or replay.get(replay_key)
        if existing:
            context[namespace][row["id"]] = existing
            if protected:
                protect_later.add(existing)
            return
        submitted = identities.get(native["identity_key"])
        if submitted is None:
            submitted = identities[native["identity_key"]] = str(uuid4())
            pending_submissions.append({"id": submitted, "title": native["title"], "artist": native["artist"],
                "release_name": native["release_name"], "track_number": None, "duration_ms": None,
                "identity_key": bytes.fromhex(native["identity_key"]), "created_at_us": now})
        payload = objects(row["raw_payload"])
        native_payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        enrichment = {k: v for k, v in payload.items() if k.startswith("_")}
        pending_events.append({"id": target_id, "user_id": row["user_id"], "listened_at_us": native["time_us"],
            "submitted_id": submitted, "received_at_us": now, "excluded_from_completion": int(protected),
            "ingestion_source_id": source_id, "item_key": item_key, "replay_key": bytes.fromhex(native["replay_key"]),
            "source_time": native["native_source_time"], "time_semantics": "end" if native["format"] != "lastfm" else "unspecified",
            "precision": native["source_precision"], "original_report_json": {
                "source_payload": native_payload, "historical_enrichment": enrichment,
                "migration": {"revision": "0005", "legacy_table": "spotify_streaming_events" if namespace == "raw_map" else "imported_listening_events",
                              "legacy_id": row["id"], "received_at_basis": "migration capture",
                              "source_format": native["format"], "time_zone_basis": "legacy adapter UTC"}},
            "album_id": None, "resolution_status": "pending", "resolution_json": None, "next_check_us": None})
        playback[key] = replay[replay_key] = target_id
        context[namespace][row["id"]] = target_id
        if len(pending_events) >= 1000:
            flush()

    query = connection.exec_driver_sql("SELECT * FROM spotify_streaming_events ORDER BY import_session_id,id").mappings()
    receipt_owners = {r["id"]: r["user_id"] for r in context["receipts"]}
    receipt_providers = {r["id"]: r["source"] for r in context["receipts"]}
    next_id = connection.exec_driver_sql("SELECT coalesce(max(id),0)+1 FROM spotify_streaming_events").scalar()
    native_rows = [r for r in context["candidates"] if r["source"] != "spotify_import"]
    def order(item):
        kind, row = item
        return (row["import_session_id"] if row["import_session_id"] is not None else 2**63 - 1, kind, row["id"])
    lastfm = sorted(((1, row) for row in native_rows), key=order)
    # Earliest retained receipt, then row ID. Do not favor one provider by migration order.
    for kind, row in merge(((0, row) for row in query), lastfm, key=order):
        if kind == 0:
            if receipt_owners.get(row["import_session_id"]) != row["user_id"] or receipt_providers.get(row["import_session_id"]) != "spotify_import":
                raise ValueError("Legacy Spotify origin has the wrong owner or provider")
            accept(row, native_spotify(row), row["id"], row["import_session_id"],
                   json.dumps([row["source_file"], row["source_index"]], separators=(",", ":")),
                   row["id"] in context["protected_spotify"], "raw_map")
        else:
            if row["source"] != "lastfm":
                raise ValueError("Unknown legacy source; run source-specific preflight")
            source_id = row["import_session_id"] or context["internal_ids"][row["user_id"]]
            if row["import_session_id"] and (receipt_owners.get(source_id) != row["user_id"] or receipt_providers.get(source_id) != "lastfm"):
                raise ValueError("Legacy Last.fm origin has the wrong owner or provider")
            accept(row, _lastfm(row), next_id, source_id, row["event_fingerprint"],
                   row["match_status"] in ("processed_album_listen", "duplicate_listen", "resolved"), "lastfm_map")
            next_id += 1
    flush()
    for start in range(0, len(protect_later), 500):
        ids = sorted(protect_later)[start:start + 500]
        connection.execute(sa.update(events).where(events.c.id.in_(ids)).values(excluded_from_completion=1))
    context["submitted_count"] = len(identities)
    context["event_count"] = len(playback)
