"""Stage accepted plays and checkpoint acquisition in a caller-owned write."""

from dataclasses import dataclass

from backend.app.observability import count
from backend.app.observability.database import stage_effects

from backend.app.database.repositories.ingestion_source_repository import (
    IngestionSourceRepository,
    SourceSnapshot,
)
from backend.app.database.repositories.listening.acquisition_batch import StagedReport
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.listening.plays import AcceptedPlay, RecheckOriginal, SkippedPlay


@dataclass
class AcquisitionBatch:
    """Prepared work plus fixed-category acquisition diagnostics."""

    items: list[AcceptedPlay | RecheckOriginal | SkippedPlay]


@dataclass(frozen=True)
class StagedAcquisition:
    """Detached checkpoint and current event IDs staged in the caller's write."""

    snapshot: SourceSnapshot
    current_event_ids: frozenset[int]
    counts: dict[str, int]


def stage_acquisition(session, snapshot: SourceSnapshot, batch: AcquisitionBatch, *, now_us, checkpoint,
                      progress=None, import_status=None) -> StagedAcquisition:
    """Stage source rows and their checkpoint in one caller-owned listening write.

    Args:
        session: Session already inside a fresh listening_write unit.
        snapshot: Source state captured before provider work.
        batch: Prepared plays and bounded skip categories.
        now_us: Commit timestamp.
        checkpoint: New source checkpoint fields.
        progress: Additional import progress, including the phase.
        import_status: Optional import lifecycle change.

    Returns:
        Updated source snapshot, distinct current nonexcluded event IDs, and counts.
    """
    sources = IngestionSourceRepository(session)
    source = sources.require_snapshot(snapshot)
    events = SongEventRepository(session)
    # A receipt accumulates its bounded outcome counts across archive batches.
    # A connection reports the most recent poll using its current checkpoint.
    counts = dict((source.progress_json or {}).get("counts", {}))
    before_counts = dict(counts)
    count("source_rows_prepared", len(batch.items))
    counts["seen"] = counts.get("seen", 0) + len(batch.items)
    accepted = []
    for item in batch.items:
        if isinstance(item, SkippedPlay):
            counts[item.reason.value] = counts.get(item.reason.value, 0) + 1
        else:
            accepted.append(item)
    outcomes, current_events = events.stage_batch(
        source, (_stage_report(item) for item in accepted), now_us=now_us,
    )
    for item, outcome in zip(accepted, outcomes):
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome == "accepted" and isinstance(item, AcceptedPlay) and item.release_name is None:
            counts["missing_album"] = counts.get("missing_album", 0) + 1

    if progress is not None:
        progress = {**source.progress_json, **progress, "counts": counts}
    else:
        checkpoint = {**checkpoint, "counts": counts}
    row = sources.checkpoint_snapshot(snapshot, checkpoint=checkpoint, now_us=now_us,
                                      progress=progress, import_status=import_status)
    stage_effects(session, committed_batch_count=1,
                  committed_skipped_rows=sum(isinstance(item, SkippedPlay) for item in batch.items), **{
        f"committed_{key}_rows": value - before_counts.get(key, 0)
        for key, value in counts.items()
    })
    return StagedAcquisition(SourceSnapshot.capture(row), frozenset(current_events), counts)


def _stage_report(item):
    """Project a validated play or known replay to repository columns.

    Args:
        item: A validated play or a request to check whether an original was retained.
    """
    if type(item) is AcceptedPlay:
        original = item.original
        identity = {"title": item.title, "artist": item.artist, "release_name": item.release_name,
                    "track_number": item.track_number, "duration_ms": item.duration_ms,
                    "identity_key": item.identity_key()}
        report = item.report
    elif type(item) is RecheckOriginal:
        original = item.original
        identity = None
        report = {"source_payload": original.payload}
    else:
        raise TypeError("Expected accepted play or replay recheck")
    return StagedReport(event={
        "listened_at_us": original.listened_at_us, "item_key": original.item_key,
        "replay_key": original.replay_key, "source_time": original.source_time,
        "time_semantics": original.time_semantics, "precision": original.precision,
        "original_report_json": report,
    }, identity=identity, native_replay_ignored_fields=original.native_replay_ignored_fields)
