"""Bound SQLite round trips while preserving input-order acquisition semantics."""

import json
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.models.listening import SongEvent, SubmittedMetadata
from backend.app.database.repositories.ingestion_source_repository import SourceConflict
from backend.app.database.repositories.listening.transaction import require_write


# The largest lookup uses three parameters per input.
SQLITE_PORTABLE_BIND_LIMIT = 999
WRITE_CHUNK_ROWS = 300


class ReplayRecheckRequired(RuntimeError):
    """An unhydrated replay vanished before the atomic write."""


@dataclass(frozen=True)
class StagedReport:
    """Repository input with original columns and validated submitted fields."""

    event: dict
    identity: dict | None
    native_replay_ignored_fields: frozenset[str] = frozenset()


def verify_replay(original, listened_at_us, payload, *, source_id, item_key, replay_key,
                  native_replay_ignored_fields=frozenset()):
    """Reject conflicting data before treating an existing original as a replay.

    Args:
        original: Original event column mapping.
        listened_at_us: UTC microseconds reported by the new input.
        payload: Native payload reported by the new input.
        source_id: Incoming receipt or connection identifier.
        item_key: Incoming source-local item identifier.
        replay_key: Incoming native identity digest.
        native_replay_ignored_fields: Top-level adapter fields ignored for distinct native replay items.
    """
    # Sorted JSON preserves object-key independence and distinguishes booleans
    # from numbers; 1 and 1.0 also differ under this exact serialization policy.
    retained = original["original_report_json"]["source_payload"]
    same_item = original["ingestion_source_id"] == source_id and original["item_key"] == item_key
    if not same_item:
        retained = {key: value for key, value in retained.items() if key not in native_replay_ignored_fields}
        payload = {key: value for key, value in payload.items() if key not in native_replay_ignored_fields}
    retained_json = json.dumps(retained, sort_keys=True, allow_nan=False)
    reported_json = json.dumps(payload, sort_keys=True, allow_nan=False)
    if (original["replay_key"] != replay_key or original["listened_at_us"] != listened_at_us
            or retained_json != reported_json):
        raise SourceConflict("Stable source key conflicts with original report")


def _identity_ids(connection, reports, now_us):
    """Reuse or bulk-insert submitted identities under the existing write lock.

    Args:
        connection: SQLAlchemy connection holding the listening write unit.
        reports: Unmatched accepted reports with validated submitted fields.
        now_us: Creation time for new identities.
    """
    columns = SubmittedMetadata.__table__
    identities = {}
    for item in reports:
        identities.setdefault(item.identity["identity_key"], item.identity)
    if not identities:
        return {}
    present = dict(connection.execute(select(columns.c.identity_key, columns.c.id).where(
        columns.c.identity_key.in_(identities)
    )).tuples().all())
    new = [
        dict(fields, id=str(uuid4()), created_at_us=now_us)
        for key, fields in identities.items() if key not in present
    ]
    if new:
        connection.execute(insert(columns), new)
        present.update((fields["identity_key"], fields["id"]) for fields in new)
    return present


def stage_chunk(session, source, reports, *, now_us):
    """Retain validated event rows and identify duplicates in their input order.

    Args:
        session: Active listening write session.
        source: Already revalidated acquisition-eligible source.
        reports: A bounded sequence of staged reports, in acquisition order.
        now_us: UTC epoch microseconds for new submitted metadata.

    Returns:
        List of per-report outcome strings and current nonexcluded event IDs.
    """
    require_write(session)
    connection = session.connection()
    table = SongEvent.__table__
    c = table.c
    playback_fields = (c.id, c.listened_at_us, c.submitted_id, c.excluded_from_completion)
    replay_fields = (*playback_fields, c.item_key, c.replay_key, c.ingestion_source_id, c.original_report_json)
    replay_matches = connection.execute(select(*replay_fields).where(
        c.user_id == source.user_id, c.replay_key.in_({item.event["replay_key"] for item in reports}),
    )).mappings()
    by_replay = {row["replay_key"]: row for row in replay_matches}
    item_matches = connection.execute(select(*replay_fields).where(
        c.ingestion_source_id == source.id, c.item_key.in_({item.event["item_key"] for item in reports}),
    )).mappings()
    by_item = {row["item_key"]: row for row in item_matches}
    unresolved = [item for item in reports if item.event["replay_key"] not in by_replay
                  and item.event["item_key"] not in by_item and item.identity is not None]
    identities = _identity_ids(connection, unresolved, now_us)
    requested = {(item.event["listened_at_us"], identities[item.identity["identity_key"]]) for item in unresolved}
    playback = {}
    if requested:
        stored = connection.execute(select(*playback_fields).where(
            tuple_(c.user_id, c.listened_at_us, c.submitted_id).in_(
                [(source.user_id, moment, submitted_id) for moment, submitted_id in requested]
            ),
        )).mappings()
        playback.update(((row["listened_at_us"], row["submitted_id"]), row) for row in stored)

    outcomes, retained, new = [], set(), []
    for item in reports:
        row = item.event
        moment = row["listened_at_us"]
        replay = by_replay.get(row["replay_key"])
        local = by_item.get(row["item_key"])
        if replay is not None and local is not None and replay != local:
            outcomes.append("conflicting_key")
            continue
        existing = replay or local
        if existing is not None:
            try:
                verify_replay(existing, moment, row["original_report_json"]["source_payload"],
                              source_id=source.id, item_key=row["item_key"], replay_key=row["replay_key"],
                              native_replay_ignored_fields=item.native_replay_ignored_fields)
            except SourceConflict:
                outcomes.append("conflicting_key")
                continue
        else:
            if item.identity is None:
                raise ReplayRecheckRequired("Original replay disappeared before checkpoint")
            submitted_id = identities[item.identity["identity_key"]]
            key = (moment, submitted_id)
            existing = playback.get(key)
            if existing is None:
                row = dict(row, user_id=source.user_id, ingestion_source_id=source.id,
                           submitted_id=submitted_id, received_at_us=now_us,
                           excluded_from_completion=0, resolution_status="pending")
                by_replay[row["replay_key"]] = by_item[row["item_key"]] = playback[key] = row
                new.append(row)
                outcomes.append("accepted")
                continue
        if existing.get("id") is not None and not existing["excluded_from_completion"]:
            retained.add(existing["id"])
        outcomes.append("duplicate")

    if new:
        # RETURNING can combine several input rows into one statement. Keep its
        # bindings within the same portable SQLite budget as the indexed lookups.
        statement = insert(table).returning(c.id).execution_options(
            insertmanyvalues_page_size=SQLITE_PORTABLE_BIND_LIMIT // len(new[0]),
        )
        retained.update(connection.execute(statement, new).scalars())
    return outcomes, retained
