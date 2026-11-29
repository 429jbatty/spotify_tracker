"""Coordinate snapshot, provider work, and atomic checkpoint for Spotify sync."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timezone

from sqlalchemy.orm import Session
import structlog
from structlog.contextvars import bind_contextvars

from backend.app.authorization import AuthorizedProfile
from backend.app.clients.spotify_user import create_user_spotify_client
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.repositories.spotify_credentials_repository import SpotifyCredentialsRepository
from backend.app.database.repositories.spotify_tracking_records import (
    TrackingCatalogAmbiguity, TrackingGuard, TrackingIdentityConflict, TrackingSnapshot,
)
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.database.transactions import begin_read, begin_write
from backend.app.persistence_logging import database_error_fields
from backend.app.services.spotify_access_service import (
    SPOTIFY_SYNC_UNAVAILABLE_MESSAGE, SpotifySyncAccessUnavailable,
)
from backend.app.services.spotify_tracking.models import (
    PreparedTracking, ScheduledTrackingTarget, TrackingConflict, TrackingDisconnected, TrackingFailed,
    TrackingProfileNotFound,
)
from backend.app.services.spotify_tracking.preparation import prepare_tracking


OpenSession = Callable[[], AbstractContextManager[Session]]
logger = structlog.get_logger(__name__)


def run_tracking(
    target: AuthorizedProfile | ScheduledTrackingTarget,
    open_session: OpenSession,
) -> dict[str, int]:
    """Read a snapshot, prepare outside the database session, then checkpoint."""
    if not isinstance(target, (AuthorizedProfile, ScheduledTrackingTarget)):
        raise TypeError("Spotify tracking requires an owner context or scheduled target.")
    bind_contextvars(sync_phase="read_snapshot")
    snapshot = _load_snapshot(open_session, target)
    guard = snapshot.guard
    bind_contextvars(user_id=guard.user_id)
    logger.info("spotify_sync_started")

    try:
        bind_contextvars(sync_phase="initialize_spotify_client")
        prepared = prepare_tracking(snapshot, create_user_spotify_client(snapshot.refresh_token))
        bind_contextvars(sync_phase="checkpoint")
        return _commit_tracking_result(open_session, snapshot, prepared, target)
    except TrackingIdentityConflict:
        raise TrackingConflict() from None
    except TrackingConflict:
        raise
    except Exception:
        _record_failure(open_session, snapshot, target)
        raise


def _load_snapshot(
    open_session: OpenSession, target: AuthorizedProfile | ScheduledTrackingTarget,
) -> TrackingSnapshot:
    """Read credentials, progress, and membership identities consistently."""
    user_slug = target.user_slug
    while True:
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            begin_read(session)
            snapshot = repository.read_snapshot(user_slug)
            if snapshot is not None:
                bind_contextvars(user_id=snapshot.guard.user_id)
            guard = _validate_initial(snapshot.guard if snapshot is not None else None, target)
            if not snapshot.refresh_token:
                raise TrackingDisconnected("Spotify refresh token is missing.")
            if snapshot.account.is_recorded and snapshot.account.spotify_user_id != guard.spotify_user_id:
                raise TrackingConflict()
            if guard.generation is not None:
                return snapshot

        # Older profiles may lack a generation. Initialize it under the write
        # lock, then read the full snapshot again in a fresh transaction.
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            begin_write(session)
            current = _validate_initial(repository.read_guard(user_slug), target)
            if current.user_id != guard.user_id or current.profile_uuid != guard.profile_uuid:
                raise TrackingConflict()
            if current.generation is None:
                spotify_tracking_state.stage_generation(session, current.user_id)
                session.commit()


def _is_authorized(
    guard: TrackingGuard | None, target: AuthorizedProfile | ScheduledTrackingTarget,
) -> bool:
    if isinstance(target, AuthorizedProfile):
        return (
            guard is not None
            and guard.user_id == target.profile_id
            and guard.profile_uuid == target.profile_uuid
            and guard.owner_account_id == target.actor_account_id
        )
    if isinstance(target, ScheduledTrackingTarget):
        return True
    raise TypeError("Spotify tracking requires an owner context or scheduled target.")


def _validate_initial(
    guard: TrackingGuard | None, target: AuthorizedProfile | ScheduledTrackingTarget,
) -> TrackingGuard:
    if not _is_authorized(guard, target):
        raise TrackingConflict()
    if guard is None:
        raise TrackingProfileNotFound(f"User not found: {target.user_slug}")
    if not guard.is_active or not guard.spotify_sync_enabled:
        raise SpotifySyncAccessUnavailable(SPOTIFY_SYNC_UNAVAILABLE_MESSAGE)
    if not guard.has_credentials:
        raise TrackingDisconnected("Spotify is not connected for this user.")
    return guard


def _guard_matches(
    current: TrackingGuard | None, captured: TrackingGuard,
    target: AuthorizedProfile | ScheduledTrackingTarget,
) -> bool:
    """Recheck eligibility and captured profile and connection identities."""
    return (
        current is not None
        and current.user_id == captured.user_id
        and current.profile_uuid == captured.profile_uuid
        and current.is_active
        and current.spotify_sync_enabled
        and current.has_credentials
        and current.spotify_user_id == captured.spotify_user_id
        and current.generation == captured.generation
        and _is_authorized(current, target)
    )


def _commit_tracking_result(
    open_session: OpenSession, snapshot: TrackingSnapshot, prepared: PreparedTracking,
    target: AuthorizedProfile | ScheduledTrackingTarget,
) -> dict[str, int]:
    """Revalidate under the write lock and commit listens, progress, and status together."""
    guard = snapshot.guard
    with open_session() as session:
        repository = SpotifyTrackingRepository(session)
        begin_write(session)
        if not _guard_matches(repository.read_guard(guard.user_slug), guard, target):
            raise TrackingConflict()
        if spotify_tracking_state.read_checkpoint_account(session, guard.user_id) != snapshot.account:
            raise TrackingConflict()

        membership_count = 0
        deferred = []
        credit_album_ids = []
        for intent in prepared.completions:
            completion = intent.completion
            try:
                staged = repository.stage_completed_listen(
                    guard.user_id, artist=completion.artist, title=completion.title,
                    listened_at=completion.listened_at, metadata=intent.metadata, repeat_hint=intent.repeat_hint,
                    can_fill_metadata=intent.can_fill_metadata,
                    previous_memberships=snapshot.memberships.values(),
                )
            except TrackingCatalogAmbiguity:
                # Resolution detects ambiguity before staging changes for this intent.
                deferred.append(completion)
                continue
            membership_count += staged.membership_added
            if staged.credits_changed:
                credit_album_ids.append(staged.album_id)
        if credit_album_ids:
            CreditRepository(session).stage_changed_album_credits(credit_album_ids)

        spotify_tracking_state.stage_progress(
            session, guard.user_id, cursor=prepared.cursor, partials=prepared.partials,
            deferred_completions=tuple(deferred),
        )
        spotify_tracking_state.stage_checkpoint_account(session, guard.user_id, guard.spotify_user_id)
        bind_contextvars(sync_phase="stage_sync_success")
        SpotifyCredentialsRepository(session).stage_sync_success(
            guard.user_id, synced_at=datetime.now(timezone.utc).isoformat(),
        )
        spotify_tracking_state.stage_generation(session, guard.user_id)
        bind_contextvars(sync_phase="commit_checkpoint")
        session.commit()

    bind_contextvars(checkpoint_committed=True)
    if deferred:
        logger.warning("spotify_sync_catalog_ambiguity", deferred_completions=len(deferred))
    return {
        "tracks_fetched": prepared.tracks_fetched,
        "completed_albums": len(prepared.completions) - len(deferred),
        "deferred_completions": len(deferred),
        "net_album_count_change": membership_count,
    }


def _record_failure(
    open_session: OpenSession, snapshot: TrackingSnapshot,
    target: AuthorizedProfile | ScheduledTrackingTarget,
) -> None:
    """Record an unexpected failure while the run still owns its checkpoint version."""
    guard = snapshot.guard
    try:
        with open_session() as session:
            repository = SpotifyTrackingRepository(session)
            begin_write(session)
            if not _guard_matches(repository.read_guard(guard.user_slug), guard, target):
                return
            if spotify_tracking_state.read_checkpoint_account(session, guard.user_id) != snapshot.account:
                return
            SpotifyCredentialsRepository(session).stage_sync_error(guard.user_id, message=str(TrackingFailed()))
            session.commit()
    except Exception as exc:
        logger.warning(
            "spotify_sync_error_status_write_failed", error_type=type(exc).__name__,
            **database_error_fields(exc),
        )
