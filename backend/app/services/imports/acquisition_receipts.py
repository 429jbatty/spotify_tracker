"""Receipt presentation and lifecycle for upload and finite-poll workers."""

from sqlalchemy.orm import object_session

from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceSnapshot
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.schemas import ImportCommitResponse, ImportMatchingProgress, ImportPreviewSummary, ImportSessionSummary
from backend.app.services.listening.plays import iso_time, utc_us


def empty_summary() -> ImportPreviewSummary:
    """Return zero counts before an import has read any source items."""
    return ImportPreviewSummary(
        total_rows=0,
        new_event_rows=0,
        valid_rows=0,
        duplicate_rows=0,
        unresolved_rows=0,
        failed_rows=0,
        matched_existing_rows=0,
        new_album_rows=0,
        missing_album_rows=0,
        distinct_album_candidates=0,
        estimated_new_unique_albums=0,
        derived_album_listens=0,
        review_candidates=0,
    )


def queue_response(source):
    """Present a queued receipt without exposing its private artifact handle.

    Args:
        source: Newly created import source.
    """
    view = receipt_summary(source)
    return ImportCommitResponse(
        import_session_id=view.id, **view.model_dump(exclude={"id", "started_at", "completed_at"}),
    )


def receipt_summary(source):
    """Project source lifecycle and acquisition counts into the import response.

    Args:
        source: Import source with its private receipt and progress data.
    """
    receipt = source.receipt_json
    progress = source.progress_json
    legacy = source.provider == "albumary_legacy" or "legacy_receipt" in receipt
    counts = progress.get("counts", {})
    if "legacy_receipt" in receipt:
        receipt = receipt["legacy_receipt"]
    if progress.get("legacy_summary"):
        summary = empty_summary().model_copy(update=progress["legacy_summary"])
        session = object_session(source)
        conflicts = SongEventRepository(session).receipt_conflict_count(source.user_id, source.id) if session else 0
        summary.review_candidates = len(progress.get("legacy_review_candidates", [])) + conflicts
    else:
        summary = empty_summary()
        summary.total_rows = counts.get("seen", 0)
        summary.new_event_rows = counts.get("accepted", 0)
        summary.duplicate_rows = counts.get("duplicate", 0)
        summary.valid_rows = summary.new_event_rows + summary.duplicate_rows
        summary.failed_rows = sum(counts.get(reason, 0) for reason in ("invalid", "conflicting_key", "missing_required_names"))
        summary.missing_album_rows = counts.get("missing_album", 0)
        session = object_session(source)
        if session is not None:
            states, listens, matching = SongEventRepository(session).receipt_outcomes(
                source.user_id, source.id, now_us=None if legacy else utc_us(),
            )
            if matching is not None:
                summary.matching = ImportMatchingProgress(**matching)
            summary.unresolved_rows = states.get("pending", 0) + states.get("no_match", 0) + states.get("conflict", 0)
            summary.pending_metadata_candidates = states.get("pending", 0) + states.get("no_match", 0)
            summary.review_candidates = states.get("conflict", 0)
            summary.derived_album_listens = listens
        else:
            summary.unresolved_rows = summary.new_event_rows
        summary.progress_current = summary.total_rows
        summary.reported_total = progress.get("provider_reported_total")
        summary.progress_total = progress.get("source_rows_reported") or summary.total_rows
        summary.progress_label = {
            "queued": "Queued", "fetching": "Fetching Last.fm scrobbles",
            "storing": "Storing Spotify plays", "acquired": "Acquisition complete",
            "awaiting_spotify_catalog": "Waiting for Spotify track metadata", "failed": "Failed",
        }.get(progress.get("phase"))
    return ImportSessionSummary(
        id=source.id, source="spotify_import" if source.provider == "spotify" else source.provider,
        status=source.import_status, source_user_id=receipt.get("username", source.account_key),
        session_name=receipt.get("session_name"),
        started_at=iso_time(source.created_at_us),
        completed_at=iso_time(source.finished_at_us) if source.finished_at_us is not None else None,
        original_filename=receipt.get("original_filename"), file_size_bytes=receipt.get("file_size_bytes"),
        file_sha256=receipt.get("file_sha256"), zip_member_count=progress.get("zip_member_count", receipt.get("zip_member_count")),
        duplicate_of_import_session_id=receipt.get("duplicate_of_import_session_id"),
        summary=summary,
    )


def change_progress(session, snapshot, *, now_us, phase, status="running", **fields):
    """Change the receipt phase while preserving already committed acquisition work.

    Args:
        session: Session inside a fresh listening write transaction.
        snapshot: Source generation observed by this worker.
        now_us: New checkpoint timestamp.
        phase: Receipt's acquisition phase.
        status: New source lifecycle status.
        **fields: Bounded progress data to store alongside the phase.
    """
    repository = IngestionSourceRepository(session)
    current = repository.require_snapshot(snapshot)
    row = repository.checkpoint_snapshot(
        snapshot, checkpoint=current.checkpoint_json, now_us=now_us,
        progress={**current.progress_json, "phase": phase, **fields}, import_status=status,
    )
    return SourceSnapshot.capture(row)
