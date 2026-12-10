"""Public import entry points and owned background acquisition dispatch."""

from collections.abc import Callable
import time
from typing import Protocol

import structlog
from sqlalchemy.orm import Session
from structlog.contextvars import bound_contextvars, get_contextvars

from backend.app.observability import operation, current_operation, set_fields, stage
from backend.app.observability.measurements import measured

from backend.app.clients.spotify_catalog import SpotifyCatalogUnavailable
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.persistence_logging import database_error_fields
from backend.app.schemas import ImportSessionSummary
from backend.app.services.imports.acquisition_receipts import change_progress, receipt_summary
from backend.app.services.imports.history import import_history, import_session_logs
from backend.app.services.imports.lastfm import commit_import, lastfm_import, preview_import
from backend.app.services.imports.spotify import spotify_zip_import
from backend.app.services.imports.spotify_source import create_spotify_import_session
from backend.app.services.listening.ingestion import StagedAcquisition
from backend.app.services.listening.plays import iso_time, utc_us
from backend.app.services.listening.resolution import run_due_resolution


__all__ = [
    "preview_import", "commit_import", "create_spotify_import_session",
    "run_import_session", "resumable_import_session_ids", "import_history", "import_session_logs",
]
logger = structlog.get_logger(__name__)


class ImportHandler(Protocol):
    """Finite acquisition and idempotent resource cleanup for one receipt."""

    def acquire(self, receipt: dict, snapshot: SourceSnapshot) -> StagedAcquisition:
        """Commit the acquisition.

        Args:
            receipt: Private provider-specific acquisition receipt.
            snapshot: Source identity and state before acquisition.

        Returns:
            Source snapshot and current events after the acquired marker commits.
        """

    def release_artifact(self, receipt: dict) -> None:
        """Release any retained acquisition artifact.

        Args:
            receipt: Private receipt with any provider-specific resource handle.
        """


IMPORT_HANDLERS: dict[tuple[str, str, str], Callable[[Session], ImportHandler]] = {
    ("import", "lastfm", "poll"): lastfm_import,
    ("import", "spotify", "upload"): spotify_zip_import,
}


def _handler_for(source):
    """Select a factory using the source's persisted kind, provider and transport.

    Args:
        source: Owned acquisition source row.

    Returns:
        Handler factory for the source combination, or None if unsupported.
    """
    return IMPORT_HANDLERS.get((source.kind, source.provider, source.transport))


def pending_import_events(session, snapshot, *, now_us):
    """Select persisted resolution work from this receipt before profile backlog.

    Args:
        session: Session used for the pending-event read.
        snapshot: Owned acquisition source identity.
        now_us: Timestamp for retry eligibility.
    """
    return SongEventRepository(session).due(
        now_us=now_us, user_id=snapshot.user_id, source_id=snapshot.source_id,
    )


@measured("finalize_receipt")
def _finish_acquisition(session, snapshot):
    """Mark a retained acquisition complete and expose its pending batch.

    Args:
        session: Worker session initially outside a transaction.
        snapshot: Acquired receipt state as of its last committed checkpoint.
    """
    now_us = utc_us()
    pending = pending_import_events(session, snapshot, now_us=now_us)
    pending_batch_count = len(pending)
    session.rollback()
    with listening_write(session):
        change_progress(session, snapshot, now_us=now_us, phase="acquired", status="completed")
        sources = IngestionSourceRepository(session)
        row = sources.require(snapshot.user_id, snapshot.source_id)
        sources.log_import(row.id, timestamp=iso_time(now_us), level="info", phase="acquired",
                           message="Source acquisition completed.", metadata=row.progress_json.get("counts"))
        result = receipt_summary(row)
    logger.info("import_acquired", source=result.source, new_source_rows=result.summary.new_event_rows,
                duplicate_source_rows=result.summary.duplicate_rows, pending_batch_count=pending_batch_count)
    return result


def run_import_session(session: Session, import_session_id: int) -> ImportSessionSummary:
    """Run acquisition and a separately observable, optional resolution pass."""
    context = get_contextvars()
    with operation("acquisition", trigger=context.get("trigger", "import"),
                   caused_by_operation_id=context.get("caused_by_operation_id"),
                   import_session_id=import_session_id, source_kind="import") as attempt:
        dispatched = context.get("dispatch_started_monotonic")
        if isinstance(dispatched, (int, float)):
            set_fields(queue_wait_ms=round(max(0, time.perf_counter() - dispatched) * 1000, 3))
        result, snapshot, preferred_ids = _acquire_import_session(session, import_session_id)
    if snapshot is not None:
        with operation("metadata_resolution", trigger=context.get("trigger", "import"), caused_by_operation_id=attempt.operation_id,
                       user_id=snapshot.user_id, import_session_id=import_session_id, scope="profile"):
            run_due_resolution(session, user_id=snapshot.user_id, source_id=import_session_id, preferred_ids=preferred_ids)
    return result


def _acquire_import_session(session: Session, import_session_id: int):
    """Acquire a queued upload or finite Last.fm fetch from the real worker.

    Args:
        session: Fresh worker session from the application factory.
        import_session_id: Receipt ID scheduled by a route or startup recovery.
    """
    sources = IngestionSourceRepository(session)
    row = sources.import_for_worker(import_session_id)
    factory = _handler_for(row) if row is not None else None
    if factory is None:
        raise KeyError("Import receipt not found.")
    set_fields(user_id=row.user_id, source_id=row.id, source_provider=row.provider,
               source_transport=row.transport)
    if row.import_status in ("completed", "failed"):
        current_operation().outcome = "no_work"
        return receipt_summary(row), None, ()
    snapshot = SourceSnapshot.capture(row)
    receipt, provider, phase, transport = row.receipt_json, row.provider, row.progress_json["phase"], row.transport
    session.rollback()
    set_fields(user_id=snapshot.user_id, source_id=snapshot.source_id, source_provider=provider,
               source_transport=transport, checkpoint_committed=False)

    started = time.perf_counter()
    with bound_contextvars(user_id=snapshot.user_id, import_session_id=import_session_id):
        logger.info("import_started", source=provider)
        try:
            handler = factory(session)
            preferred_ids = ()
            if phase != "acquired":
                staged = handler.acquire(receipt, snapshot)
                snapshot, preferred_ids = staged.snapshot, staged.current_event_ids
            with stage("release_artifact"):
                handler.release_artifact(receipt)
            result = _finish_acquisition(session, snapshot)
        except SourceConflict:
            # Another worker already advanced or invalidated this source.
            with session.begin():
                current_operation().outcome = "conflict"
                return receipt_summary(sources.require(snapshot.user_id, snapshot.source_id)), None, ()
        except Exception as exc:
            if isinstance(exc, SpotifyCatalogUnavailable):
                current_operation().outcome = "deferred"
            logger.error("import_failed", source=provider, error_type=type(exc).__name__,
                         duration_ms=round((time.perf_counter() - started) * 1000, 3), **database_error_fields(exc))
            exc._albumary_import_logged = True
            raise

        set_fields(receipt_total_accepted_rows=result.summary.new_event_rows,
                   receipt_total_duplicate_rows=result.summary.duplicate_rows)
        return result, snapshot, preferred_ids


def resumable_import_session_ids(session: Session) -> list[int]:
    """Return queued and interrupted acquisition receipts for startup recovery.

    Args:
        session: Session used by the startup dispatcher.
    """
    return [source.id for source in IngestionSourceRepository(session).imports(active=True)
            if _handler_for(source) is not None]
