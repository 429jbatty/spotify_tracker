"""Read acquisition receipt history and its existing import log stream."""

from sqlalchemy.orm import Session

from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.schemas import ImportSessionLogEntry, ImportSessionSummary
from backend.app.services.imports.acquisition_receipts import receipt_summary


def import_history(session: Session, user_id: int) -> list[ImportSessionSummary]:
    """Return public Spotify ZIP and Last.fm receipts for one owner.

    Args:
        session: Request session.
        user_id: Authorized owning profile ID.
    """
    return [receipt_summary(row) for row in IngestionSourceRepository(session).imports(user_id=user_id)
            if row.provider in ("lastfm", "spotify")]


def import_session_logs(
    session: Session,
    user_id: int,
    import_session_id: int,
    *,
    limit: int = 100,
    order: str = "asc",
) -> list[ImportSessionLogEntry]:
    """Return bounded receipt logs, keeping internal artifacts private.

    Args:
        session: Request session.
        user_id: Authorized owning profile ID.
        import_session_id: Requested receipt ID.
        limit: Maximum entries to read, capped at 500.
        order: Ascending or descending chronology.
    """
    rows = IngestionSourceRepository(session).import_logs(user_id, import_session_id, limit=limit, order=order)
    return [ImportSessionLogEntry(**vars(row), metadata=row.metadata_json or {}) for row in rows]
