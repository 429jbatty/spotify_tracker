"""Frozen catalog, library, receipt and diagnostic transfer for 0005."""

import json
from uuid import UUID, uuid4

import sqlalchemy as sa

from .legacy import TRACKING_KEYS, objects, rows, time_us
from .policy import digest, legacy_time


def copy_catalog(connection, schema, ctx):
    owners = {}
    for row in rows(connection, "_legacy_user_albums_v1"):
        owners.setdefault(row["album_id"], set()).add(row["user_id"])
    for row in rows(connection, "_legacy_albums_v1"):
        values = dict(row)
        values["metadata_json"] = objects(values["metadata_json"])
        group = values["release_group_mbid"] or None
        if group and str(UUID(group)) != group:
            raise ValueError("Noncanonical release group; run preflight")
        if not group and len(owners.get(row["id"], ())) != 1:
            raise ValueError("Unresolved album needs explicit private ownership mapping")
        values.update(owner_user_id=None if group else next(iter(owners[row["id"]])),
                      release_group_mbid=group, release_mbid=values["release_mbid"] or None,
                      tracklist_json=None, metadata_updated_at_us=None)
        connection.execute(sa.insert(schema.tables["albums"]), values)
    for row in rows(connection, "_legacy_user_albums_v1"):
        tags = json.loads(row["your_tags"]) if row["your_tags"] is not None else []
        values = dict(row)
        values.update(your_tags=tags or [], added_at_us=None,
                      initial_origin_json={"kind": "legacy", "migration_source_id": ctx["internal_ids"][row["user_id"]]})
        connection.execute(sa.insert(schema.tables["user_albums"]), values)
    for row in ctx["listens"]:
        micros, precision = legacy_time(row["listened_at"])
        connection.execute(sa.insert(schema.tables["album_listens"]), {
            "id": row["id"], "user_id": row["user_id"], "album_id": row["album_id"],
            "listened_at_us": micros, "source": "legacy", "attempt_id": None,
            "legacy_context_json": {"original_listened_at": row["listened_at"], "precision": precision,
                                    "original_source": row["source"]}})


def copy_receipts(connection, schema, ctx):
    for row in ctx["candidates"]:
        source_id = row["import_session_id"] or ctx["internal_ids"][row["user_id"]]
        entry = dict(row)
        payload = entry["raw_payload"] = objects(row["raw_payload"])
        raw_ids = payload.get("_spotify_streaming_event_ids", [])
        if any(ref not in ctx["raw_map"] for ref in raw_ids):
            raise ValueError("Candidate references unavailable raw events")
        entry["song_event_ids"] = sorted({ctx["raw_map"][ref] for ref in raw_ids if ctx["raw_map"][ref] is not None})
        if row["source"] == "lastfm":
            mapped = ctx["lastfm_map"].get(row["id"])
            entry["song_event_ids"] = [mapped] if mapped else []
            # Native Last.fm reports already live on the canonical event. This
            # receipt keeps only diagnostic identity/status, not a second claim.
            entry.pop("raw_payload")
        entry["review_ref"] = f"legacy:{source_id}:{row['id']}"
        ctx["diagnostics"][source_id].append(entry)
    table = schema.tables["ingestion_sources"]
    now = ctx["now_us"]

    def insert(**overrides):
        values = dict(user_id=None, provider=None, kind="import", transport="upload", account_key=None,
                      incarnation=str(uuid4()), generation=0, created_at_us=now, updated_at_us=now,
                      import_status="completed", finished_at_us=now, receipt_json={}, progress_json={},
                      connection_state=None, checkpoint_json=None)
        values.update(overrides)
        connection.execute(sa.insert(table), values)

    for old in ctx["receipts"]:
        if old["status"] not in ("completed", "failed") or not old["completed_at"]:
            raise ValueError("Active legacy receipt requires a reviewed recovery mapping")
        provider = "spotify" if old["source"] == "spotify_import" else "lastfm" if old["source"] == "lastfm" else None
        if provider is None:
            raise ValueError("Unsupported legacy receipt provider")
        entries = ctx["diagnostics"][old["id"]]
        original = dict(old)
        original.pop("summary_json")
        insert(id=old["id"], user_id=old["user_id"], provider=provider,
               transport="upload" if provider == "spotify" else "poll", account_key=old["source_user_id"],
               created_at_us=time_us(old["started_at"]), updated_at_us=time_us(old["completed_at"]),
               import_status=old["status"], finished_at_us=time_us(old["completed_at"]),
               receipt_json={"legacy_receipt": original, "legacy_candidate_diagnostics": entries},
               progress_json={"phase": "acquired", "legacy_summary": objects(old["summary_json"]),
                              "legacy_review_candidates": [e for e in entries if e["match_status"] in ("candidate_review", "review")]})
    for user_id, receipt_id in ctx["internal_ids"].items():
        insert(id=receipt_id, user_id=user_id, provider="albumary_legacy",
               receipt_json={"internal": True, "migration_revision": "0005", **ctx["by_user"][user_id],
                             "legacy_candidate_diagnostics": ctx["diagnostics"][receipt_id]},
               progress_json={"phase": "acquired"})
    next_id = max(ctx["internal_ids"].values(), default=max([r["id"] for r in ctx["receipts"]], default=0)) + 1
    credentials = connection.exec_driver_sql("SELECT * FROM user_spotify_credentials ORDER BY user_id").mappings()
    for offset, old in enumerate(credentials):
        account = old["spotify_user_id"]
        if not account or not account.strip():
            raise ValueError("Spotify credential account must be verified before migration")
        insert(id=next_id + offset, user_id=old["user_id"], provider="spotify", kind="connection", transport="poll",
               account_key=account, import_status=None, finished_at_us=None, receipt_json=None, progress_json=None,
               connection_state="connected", checkpoint_json={"after_us": now, "account_verified": False})
    columns = [col.name for col in schema.tables["import_session_logs"].columns]
    names = ",".join('"' + name + '"' for name in columns)
    connection.exec_driver_sql(f'INSERT INTO import_session_logs ({names}) SELECT {names} FROM _legacy_import_session_logs_v1')
    for key in TRACKING_KEYS:
        connection.exec_driver_sql("DELETE FROM user_app_state WHERE key=?", (key,))


def copy_cache(connection, schema):
    table = schema.tables["album_lookup_cache"]
    for old in rows(connection, "album_metadata_cache"):
        if old["status"] != "matched":
            continue
        connection.execute(sa.insert(table), {
            "kind": "text_search", "query_key": bytes.fromhex(digest(["legacy-cache-v1", old["cache_key"]])),
            "status": "candidates", "album_id": None, "release_mbid": None,
            "result_json": {"legacy_metadata": objects(old["metadata_json"]), "artist": old["artist"],
                            "album": old["album"], "verification_required": True},
            "updated_at_us": time_us(old["updated_at"]), "next_check_us": None})
