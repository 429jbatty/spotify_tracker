"""Shared resolution eligibility and one read-only snapshot of retained work."""

from sqlalchemy import and_, case, func, not_, or_, select

from backend.app.database.models import User
from backend.app.database.models.listening import (
    IngestionSource, RecordingAutoMapping, RecordingManualMapping, SongEvent,
)


def outstanding(*columns):
    """Keep active-profile work independent of source connection and import state."""
    return select(*columns).select_from(SongEvent).join(User, User.id == SongEvent.user_id).where(
        User.is_active.is_(True), SongEvent.excluded_from_completion == 0,
        SongEvent.resolution_status.in_(("pending", "no_match")),
    )


def source_workload():
    """Use receipt provenance for both scheduling and monitoring."""
    source = IngestionSource
    return case(
        (source.kind == "connection", "live"),
        (source.provider == "albumary_legacy", "migrated"),
        (func.json_type(source.receipt_json, "$.legacy_receipt") == "object", "migrated"),
        else_="import",
    )


def parked():
    """Only a newer positive public mapping or this profile's correction wakes a parked play."""
    since = func.json_extract(SongEvent.resolution_json, "$.parked_at_us")
    own = select(RecordingManualMapping.submitted_id).where(
        RecordingManualMapping.user_id == SongEvent.user_id,
        RecordingManualMapping.submitted_id == SongEvent.submitted_id,
        RecordingManualMapping.updated_at_us > since,
    ).exists()
    shared = select(RecordingAutoMapping.submitted_id).where(
        RecordingAutoMapping.submitted_id == SongEvent.submitted_id,
        RecordingAutoMapping.recording_mbid.is_not(None),
        RecordingAutoMapping.updated_at_us > since,
    ).exists()
    # SQLite evaluates the mapping checks only for parked rows.
    flagged = func.json_extract(SongEvent.resolution_json, "$.parked") == 1
    return case((flagged, ~own & ~shared), else_=False)


def actionable():
    """Exclude parked events and deferred migrated sources from worker eligibility."""
    sources = select(IngestionSource.id).where(source_workload() != "migrated")
    return and_(SongEvent.ingestion_source_id.in_(sources), not_(parked()))


def ready(now_us):
    """Include unseen events and retries whose wait has elapsed."""
    return or_(SongEvent.next_check_us.is_(None), SongEvent.next_check_us <= now_us)


def backlog_by_source(session, now_us):
    """Measure all outstanding events in one statement, returning no native reports.

    Aggregate before inspecting receipts so large migration diagnostics are
    parsed at most once per source. Keep cleared sources visible at zero.
    """
    reason = func.json_extract(SongEvent.resolution_json, "$.reason")
    active = not_(parked())
    counts = outstanding(
        SongEvent.ingestion_source_id.label("source_id"),
        func.count().filter(active).label("outstanding_count"),
        func.count().filter(parked()).label("parked_count"),
        func.count().filter(active, SongEvent.next_check_us.is_(None)).label("untouched_count"),
        func.count().filter(active, SongEvent.next_check_us <= now_us).label("retry_due_count"),
        func.count().filter(active, SongEvent.next_check_us > now_us).label("scheduled_count"),
        func.count().filter(active, reason == "batch_budget").label("budget_count"),
        func.count().filter(active, reason == "provider_unavailable").label("provider_count"),
        func.min(SongEvent.received_at_us).filter(active, ready(now_us)).label("oldest_us"),
        func.min(SongEvent.next_check_us).filter(active, SongEvent.next_check_us <= now_us).label("oldest_retry_us"),
    ).group_by(SongEvent.ingestion_source_id).subquery()
    source = IngestionSource
    query = select(
        source.user_id, source.id.label("source_id"), source_workload().label("workload"),
        *(func.coalesce(col, 0).label(col.name) for col in counts.c if col.name.endswith("_count")),
        counts.c.oldest_us, counts.c.oldest_retry_us,
    ).join_from(source, User, source.user_id == User.id).outerjoin(
        counts, counts.c.source_id == source.id,
    ).where(
        User.is_active.is_(True),
        or_(source.provider != "albumary_legacy", select(SongEvent.id).where(
            SongEvent.ingestion_source_id == source.id,
        ).exists()),
    )
    return session.execute(query).mappings().all()
