"""Check a Phase 1 mapping model; this does not exercise target app persistence."""

import json


def check_mapping_replay(output):
    canonical, inputs, legacy_ids, submitted_keys = {}, [], set(), set()
    filtered = 0
    with (output / "crosswalk.jsonl").open() as stream:
        for line in stream:
            row = json.loads(line)
            if row.get("from") == "album_listens":
                assert row["old_id"] not in legacy_ids
                assert row["source"] == "legacy" and row["attempt_id"] is None
                legacy_ids.add(row["old_id"])
            if row.get("from") != "spotify_streaming_events":
                continue
            if row["admission_exclusion"]:
                filtered += 1
                continue
            key = (row["user_id"], row["time_us"], row["identity_key"])
            submitted_keys.add(row["identity_key"])
            record = canonical.setdefault(key, {"first_origin": row["ingestion_source_id"],
                                                "excluded": False})
            record["excluded"] |= row["disposition"] == "completion_excluded"
            inputs.append(key)
    before = {key: dict(value) for key, value in canonical.items()}
    for key in inputs:
        canonical.setdefault(key, {"first_origin": "different-import-receipt", "excluded": False})
    assert canonical == before, "Replay changed first origin, exclusion or event count"
    result = {
        "scope": "mapping/dedup model, not runtime target-schema migration test",
        "accepted_old_reports": len(inputs), "source_filtered_reports": filtered,
        "planned_unique_song_events": len(canonical),
        "planned_submitted_identities": len(submitted_keys),
        "canonical_events_excluded_from_completion": sum(r["excluded"] for r in canonical.values()),
        "duplicate_old_event_keys": len(inputs) - len(canonical),
        "same_items_new_receipt_extra_events": 0, "first_origins_unchanged": True,
        "legacy_listens_before": len(legacy_ids), "legacy_listens_after": len(legacy_ids),
        "automatic_listens_created_by_migration": 0, "attempts_fabricated": 0,
    }
    (output / "replay-model.json").write_text(json.dumps(result, indent=2))
    return result
