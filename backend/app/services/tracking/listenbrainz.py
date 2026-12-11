"""Acquire a ListenBrainz prefix and dispatch the existing metadata resolver."""

from dataclasses import dataclass, replace
from time import monotonic

import structlog

from backend.app.authorization import AuthorizedProfile, ProfileAuthorityChanged
from backend.app.clients import listenbrainz
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository, SourceConflict, SourceSnapshot
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.observability import current_operation, operation, set_fields, stage
from backend.app.persistence_logging import database_error_fields
from backend.app.schemas import ListenBrainzSyncResponse
from backend.app.services.auth import entrypoints as auth
from backend.app.services.listening.adapters.listenbrainz import parse_history_play
from backend.app.services.listening.ingestion import AcquisitionBatch, stage_acquisition
from backend.app.services.listening.plays import SECOND_US, PlayCandidate, iso_time, utc_us, validate_play
from backend.app.services.listening.resolution import run_due_resolution
from backend.app.services.tracking.listenbrainz_connection import PROVIDER, ListenBrainzCheckpoint
from backend.app.services.tracking.listenbrainz_pages import MAX_PAGES, OVERLAP_SECONDS, POLL_BUDGET_SECONDS, read_prefix
from backend.app.services.tracking.models import OpenSession, PollAcquisition, ScheduledPollTarget

logger = structlog.get_logger(__name__)
TRANSIENT_RETRY_US = 60 * SECOND_US


class ListenBrainzDisconnected(LookupError):
    """The owner profile has no active ListenBrainz source."""


class ListenBrainzSyncFailed(RuntimeError):
    """A local sync error with a message safe for request logs."""


@dataclass(frozen=True, slots=True)
class _PollSnapshot:
    source: SourceSnapshot
    profile_uuid: str
    owner_account_id: int | None
    username: str


@dataclass(frozen=True, slots=True)
class _Result:
    acquisition: PollAcquisition
    checkpoint: ListenBrainzCheckpoint
    operation_id: str


def _load_snapshot(session, target):
    scheduled = isinstance(target, ScheduledPollTarget)
    user = (UserRepository(session).get_user_by_id(target.user_id) if scheduled
            else auth.require_current_profile(session, target))
    if user is None:
        raise ProfileAuthorityChanged()
    source = IngestionSourceRepository(session).polling_connection(user.id, PROVIDER)
    if scheduled:
        if (source is None or target.provider != PROVIDER or target.transport != "poll"
                or (source.id, source.incarnation, source.generation)
                != (target.source_id, target.incarnation, target.generation)):
            raise SourceConflict("ListenBrainz sync state changed. Please try again.")
    if source is None:
        raise ListenBrainzDisconnected("ListenBrainz is not connected for this profile.")
    return _PollSnapshot(SourceSnapshot.capture(source), user.profile_uuid, user.owner_account_id, source.account_key)


def _guard_snapshot(session, target, expected):
    try:
        current = _load_snapshot(session, target)
    except ListenBrainzDisconnected:
        raise SourceConflict("ListenBrainz sync state changed. Please try again.") from None
    if current != expected:
        raise SourceConflict("ListenBrainz sync state changed. Please try again.")


def _acquire_prefix(username, checkpoint, upper_s):
    deadline = monotonic() + POLL_BUDGET_SECONDS
    covered = checkpoint.covered_through_s
    overlap_upper = min(covered, upper_s)
    overlap_floor = max(checkpoint.active_from_s - 1, overlap_upper - OVERLAP_SECONDS)
    overlap_after = max(overlap_floor, checkpoint.overlap_through_s or overlap_floor)
    has_overlap = overlap_after < overlap_upper
    lanes = {
        "forward": (covered, upper_s, MAX_PAGES - int(has_overlap)),
        "overlap": (overlap_after, overlap_upper, int(has_overlap)),
    }
    order = ("overlap", "forward") if checkpoint.overlap_first and has_overlap else ("forward", "overlap")
    prefixes, deferred_until = {}, None
    for lane in order:
        after, upper, pages = lanes[lane]
        prefix = read_prefix(username, after_s=after, upper_s=upper,
                             pages=pages if deferred_until is None else 0, deadline=deadline)
        prefixes[lane] = prefix
        deferred_until = deferred_until or prefix.deferred_until
    forward, overlap = prefixes["forward"], prefixes["overlap"]
    if not (forward.pages_read or overlap.pages_read):
        if deferred_until is not None:
            raise listenbrainz.ListenBrainzError("rate_limited", retry_at=deferred_until)
        return None
    overlap_through = overlap.through_s if overlap.through_s < overlap_upper else None
    last_error = None
    if forward.saturated or overlap.saturated:
        last_error = "incomplete_history"
    elif deferred_until is not None:
        last_error = "rate_limited"
    # If a small quota or the page-start budget deferred overlap, give it the
    # first page next time. Forward gets priority again once overlap has run.
    next_checkpoint = replace(
        checkpoint, covered_through_s=forward.through_s, overlap_through_s=overlap_through,
        overlap_first=has_overlap and bool(forward.pages_read) and not overlap.pages_read,
        catch_up_remaining=forward.through_s < upper_s or overlap_through is not None,
        last_error=last_error, retry_at_us=deferred_until * SECOND_US if deferred_until is not None else None,
    )
    # The two ranges are disjoint and each prefix is already oldest first.
    return overlap.rows + forward.rows, next_checkpoint


class ListenBrainzPoll:
    """Run one bounded acquisition for the exact scheduled or owner target."""

    def __init__(self, open_session: OpenSession):
        self.open_session = open_session

    def poll(self, target: ScheduledPollTarget) -> PollAcquisition:
        if not isinstance(target, ScheduledPollTarget):
            raise TypeError("Scheduled ListenBrainz sync requires an exact connection target.")
        return self._sync(target).acquisition

    def sync_owned(self, profile: AuthorizedProfile) -> ListenBrainzSyncResponse:
        if not isinstance(profile, AuthorizedProfile):
            raise TypeError("Manual ListenBrainz sync requires an authorized profile.")
        result = self._sync(profile)
        with operation("metadata_resolution", trigger="manual", caused_by_operation_id=result.operation_id,
                       user_id=profile.profile_id, scope="profile"):
            with self.open_session() as session:
                resolution = run_due_resolution(
                    session, user_id=profile.profile_id, preferred_ids=result.acquisition.event_ids,
                )
        return ListenBrainzSyncResponse(
            **result.acquisition.counts, counts=result.checkpoint.counts,
            resolution_selected_events=resolution.selected if resolution else 0,
            resolution_applied_events=resolution.applied if resolution else 0,
            resolution_failed=resolution is None, catch_up_remaining=result.checkpoint.catch_up_remaining,
            last_error=result.checkpoint.last_error,
            retry_at=iso_time(result.checkpoint.retry_at_us) if result.checkpoint.retry_at_us is not None else None,
        )

    def _sync(self, target):
        scheduled = isinstance(target, ScheduledPollTarget)
        with operation("acquisition", trigger="scheduled" if scheduled else "manual",
                       source_provider=PROVIDER, source_kind="connection", source_transport="poll",
                       user_id=target.user_id if scheduled else target.profile_id,
                       source_id=target.source_id if scheduled else None, checkpoint_committed=False) as attempt:
            try:
                return self._acquire(target, attempt)
            except (SourceConflict, ProfileAuthorityChanged):
                attempt.outcome = "conflict"
                set_fields(failure_category="conflict")
                raise
            except ListenBrainzDisconnected:
                attempt.outcome = "no_work"
                raise
            except listenbrainz.ListenBrainzError as exc:
                set_fields(failure_category=exc.code)
                raise
            except Exception as exc:
                set_fields(error_type=type(exc).__name__)
                logger.warning("listenbrainz_sync_failed", error_type=type(exc).__name__, **database_error_fields(exc))
                raise ListenBrainzSyncFailed("ListenBrainz sync failed. Please try again.") from None

    def _acquire(self, target, attempt):
        with stage("read_snapshot", detail=True):
            with self.open_session() as session:
                begin_read(session)
                snapshot = _load_snapshot(session, target)
        set_fields(source_id=snapshot.source.source_id)
        checkpoint = ListenBrainzCheckpoint(**snapshot.source.checkpoint)
        started_us = utc_us()
        if checkpoint.last_error == "account_not_found":
            raise listenbrainz.ListenBrainzError("account_not_found")
        if checkpoint.retry_at_us is not None and checkpoint.retry_at_us > started_us:
            code = "rate_limited" if checkpoint.last_error == "incomplete_history" else checkpoint.last_error
            raise listenbrainz.ListenBrainzError(code, retry_at=checkpoint.retry_at_us // SECOND_US)
        try:
            with stage("fetch_source", detail=True):
                prefix = _acquire_prefix(snapshot.username, checkpoint, started_us // SECOND_US)
        except listenbrainz.ListenBrainzError as exc:
            self._record_failure(target, snapshot, checkpoint, started_us, exc)
            raise

        prepared, event_ids, counts = [], frozenset(), {}
        if prefix is not None:
            rows, checkpoint = prefix
            with stage("prepare_source", detail=True):
                for row in rows:
                    candidate = parse_history_play(row, account_key=snapshot.username, active_from_s=checkpoint.active_from_s)
                    prepared.append(validate_play(candidate, started_us) if isinstance(candidate, PlayCandidate) else candidate)

            now_us = utc_us()
            checkpoint = replace(
                checkpoint, last_attempt_us=started_us,
                last_success_us=checkpoint.last_success_us if checkpoint.last_error == "incomplete_history" else now_us,
            )
            with stage("persist_acquisition", detail=True):
                with self.open_session() as session, listening_write(session):
                    _guard_snapshot(session, target, snapshot)
                    staged = stage_acquisition(
                        session, snapshot.source, AcquisitionBatch(prepared),
                        now_us=now_us, checkpoint=checkpoint.stored(),
                    )
                event_ids, counts = staged.current_event_ids, staged.counts
                checkpoint = ListenBrainzCheckpoint(**staged.snapshot.checkpoint)
                set_fields(checkpoint_committed=True)
            if checkpoint.last_error:
                set_fields(failure_category=checkpoint.last_error)
                attempt.outcome = "deferred"
        else:
            attempt.outcome = "no_work"
            checkpoint = replace(checkpoint, counts={})

        with stage("read_pending", detail=True):
            with self.open_session() as session:
                pending = SongEventRepository(session).due(
                    now_us=utc_us(), user_id=snapshot.source.user_id, preferred_ids=event_ids,
                )
        return _Result(PollAcquisition({
            "tracks_fetched": len(prepared), "accepted_plays": counts.get("accepted", 0),
            "duplicate_plays": counts.get("duplicate", 0), "pending_batch_count": len(pending),
        }, event_ids), checkpoint, attempt.operation_id)

    def _record_failure(self, target, snapshot, checkpoint, started_us, error):
        now_us = utc_us()
        retry_at_us = None
        if error.retry_at is not None:
            retry_at_us = error.retry_at * SECOND_US
        elif error.code != "account_not_found":
            retry_at_us = now_us + TRANSIENT_RETRY_US
        failed = replace(checkpoint, last_attempt_us=started_us, last_error=error.code,
                         retry_at_us=retry_at_us, catch_up_remaining=True)
        with self.open_session() as session, listening_write(session):
            _guard_snapshot(session, target, snapshot)
            IngestionSourceRepository(session).checkpoint_snapshot(
                snapshot.source, checkpoint=failed.stored(), now_us=now_us,
            )


def listenbrainz_poll(open_session: OpenSession) -> ListenBrainzPoll:
    return ListenBrainzPoll(open_session)
