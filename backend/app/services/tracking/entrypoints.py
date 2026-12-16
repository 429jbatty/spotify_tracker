"""Select and dispatch ongoing polls for connected sources."""

from collections.abc import Callable

import structlog

from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.job_database import job_session_factory
from backend.app.persistence_logging import database_error_fields
from backend.app.services.listening.resolution import run_due_resolution
from backend.app.services.tracking.backlog import report_backlog
from backend.app.services.tracking.listenbrainz import listenbrainz_poll
from backend.app.services.tracking.models import OpenSession, PollHandler, PollOutcome, ScheduledPollTarget
from backend.app.services.tracking.spotify import spotify_poll


from backend.app.observability import observed, count

logger = structlog.get_logger(__name__)
POLL_HANDLERS: dict[str, Callable[[OpenSession], PollHandler]] = {
    "spotify": spotify_poll,
    "listenbrainz": listenbrainz_poll,
}


@observed("poll_batch", trigger="scheduled")
def poll_connections(*, open_session: OpenSession, user_slug: str | None = None, poll_only: bool = False) -> list[PollOutcome]:
    """Poll each supported connection and isolate outcomes by source.

    Args:
        open_session: Factory for an independent session per unit of work.
        user_slug: Optional operator-selected profile for polling and matching.
        poll_only: Leave committed plays for the independent matcher.

    Returns:
        One outcome per selected connection in stable order.

    Raises:
        KeyError: The explicitly selected profile does not exist.
    """
    with open_session() as session:
        user_id = UserRepository(session).require_user_by_slug(user_slug).id if user_slug is not None else None
        rows = IngestionSourceRepository(session).polling_connections(tuple(POLL_HANDLERS), user_id=user_id)
        targets = [
            ScheduledPollTarget(row.user_id, row.id, row.provider, row.transport, row.incarnation, row.generation)
            for row in rows
        ]

    results, preferred_ids = [], set()
    for target in targets:
        try:
            acquired = POLL_HANDLERS[target.provider](open_session).poll(target)
        except Exception as exc:
            logger.info(
                "poll_source_failed", user_id=target.user_id, source_id=target.source_id,
                provider=target.provider, error_type=type(exc).__name__, **database_error_fields(exc),
            )
            results.append(PollOutcome(target.user_id, target.source_id, target.provider, failure="poll_failed"))
        else:
            results.append(PollOutcome(target.user_id, target.source_id, target.provider, counts=acquired.counts))
            if not poll_only:
                preferred_ids.update(acquired.event_ids)
    count("selected_source_count", len(targets))
    count("failed_source_count", sum(result.failure is not None for result in results))
    if not poll_only:
        with open_session() as session:
            run_due_resolution(session, user_id=user_id, preferred_ids=preferred_ids)
    return results


def run_tracking_for_all_users(*, poll_only=False) -> list[PollOutcome]:
    """Keep combined runs available for existing installations and local commands."""
    with job_session_factory() as sessions:
        results = poll_connections(open_session=sessions, poll_only=poll_only)
        if not poll_only:
            report_backlog(sessions)
        return results
