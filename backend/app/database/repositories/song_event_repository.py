"""Immutable reports, common playback identity and bounded due-work selection."""

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, nonblank, object_json, submission_key
from backend.app.database.models.listening import SongEvent, SubmittedMetadata
from .ingestion_source_repository import IngestionSourceRepository, SourceConflict
from .listening.transaction import require_write


@dataclass(frozen=True)
class EventResult:
    """Outcome of staging a report: retained event plus duplicate classification."""

    event: SongEvent
    duplicate: bool


class SongEventRepository:
    """Retain accepted plays independently of later metadata resolution."""

    def __init__(self, session):
        """Bind event operations to a caller-owned session.

        Args:
            session: SQLAlchemy session for reads and listening_write mutations.
        """
        self.session = session

    def submitted(self, *, title, artist, now_us, release_name=None, track_number=None, duration_ms=None):
        """Reuse or create an exact five-field submitted-metadata identity.

        Args:
            title: Reported song title.
            artist: Reported artist name.
            now_us: Creation time in UTC epoch microseconds for a new identity.
            release_name: Reported album title, or None when absent.
            track_number: Reported position string, or None when absent.
            duration_ms: Catalog track duration in milliseconds, or None when absent.

        Returns:
            The shared SubmittedMetadata row, retaining its original random UUID.

        Raises:
            ValueError: Identity fields or creation time are invalid.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        key = submission_key(title, artist, release_name, track_number, duration_ms)
        self.session.execute(insert(SubmittedMetadata).values(id=str(uuid4()), title=title, artist=artist,
            release_name=release_name, track_number=track_number, duration_ms=duration_ms,
            identity_key=key, created_at_us=integer(now_us)).on_conflict_do_nothing(index_elements=["identity_key"]))
        return self.session.scalar(select(SubmittedMetadata).where(SubmittedMetadata.identity_key == key))

    def get(self, user_id, event_id):
        """Load a song event belonging to one profile.

        Args:
            user_id: Owning profile identifier.
            event_id: Song-event identifier.

        Returns:
            The owned event.

        Raises:
            KeyError: The event is missing or inaccessible.
        """
        row = self.session.scalar(select(SongEvent).where(SongEvent.id == event_id, SongEvent.user_id == user_id))
        if row is None:
            raise KeyError("Event not found for profile")
        return row

    def stage(self, user_id, *, source_id, submitted_id, listened_at_us, received_at_us,
              item_key, replay_key, source_time, time_semantics, precision, report):
        """Retain one accepted play while preserving the first report and origin.

        Duplicate reports neither overwrite originals nor add another source claim.
        Stage events and the source checkpoint in the same listening_write transaction.

        Args:
            user_id: Owning profile identifier.
            source_id: Active ingestion source owned by the profile.
            submitted_id: Shared submitted-metadata UUID for the accepted report.
            listened_at_us: Normalized play time in UTC epoch microseconds.
            received_at_us: Acquisition time in UTC epoch microseconds.
            item_key: Stable source-local item identifier.
            replay_key: Provider-native SHA-256 digest bytes for cross-receipt replay detection.
            source_time: Original source timestamp text.
            time_semantics: Whether source_time marks start, end, or unspecified play time.
            precision: Source timestamp precision label.
            report: Original report envelope containing a source_payload object.

        Returns:
            EventResult identifying the retained event and whether it was a duplicate.

        Raises:
            SourceConflict: Source is inactive or a stable key contradicts its original report.
            ValueError: Report, timestamp, or identity-key fields are invalid.
            KeyError: The source is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        IngestionSourceRepository(self.session).require_acquiring(user_id, source_id)
        object_json(report)
        object_json(report.get("source_payload"))
        nonblank(item_key); nonblank(source_time); nonblank(precision)
        integer(listened_at_us); integer(received_at_us)
        # A SHA-256 digest is exactly 32 bytes; native identity must be stable.
        if not isinstance(replay_key, bytes) or len(replay_key) != 32:
            raise ValueError("Expected a SHA-256 replay key")
        original = self.session.scalar(select(SongEvent).where(SongEvent.user_id == user_id,
            or_(SongEvent.replay_key == replay_key,
                (SongEvent.ingestion_source_id == source_id) & (SongEvent.item_key == item_key))))
        if original:
            if original.listened_at_us != listened_at_us or original.original_report_json["source_payload"] != report["source_payload"]:
                raise SourceConflict("Stable source key conflicts with original report")
            return EventResult(original, True)
        # Native keys may differ across feeds; same-profile time plus submitted
        # identity is the second, provider-neutral playback dedupe boundary.
        original = self.session.scalar(select(SongEvent).where(SongEvent.user_id == user_id,
            SongEvent.listened_at_us == listened_at_us, SongEvent.submitted_id == submitted_id))
        if original:
            return EventResult(original, True)
        row = SongEvent(user_id=user_id, listened_at_us=listened_at_us, submitted_id=submitted_id,
            received_at_us=received_at_us, excluded_from_completion=0, ingestion_source_id=source_id,
            item_key=item_key, replay_key=replay_key, source_time=source_time, time_semantics=time_semantics,
            precision=precision, original_report_json=report, resolution_status="pending")
        self.session.add(row); self.session.flush()
        return EventResult(row, False)

    def resolve(self, user_id, event_id, *, album_id, status, explanation=None, next_check_us=None):
        """Update derived metadata resolution without changing original evidence.

        Args:
            user_id: Owning profile identifier.
            event_id: Event to update.
            album_id: Matched accessible album identifier, or None when unresolved.
            status: Resolution state: pending, resolved, conflict, or no_match.
            explanation: Derived resolution/conflict object, or None to clear it.
            next_check_us: Next eligible retry time in UTC epoch microseconds, or None.

        Returns:
            The updated event.

        Raises:
            KeyError: The event is missing or inaccessible.
            ValueError: Explanation or retry timestamp is malformed.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        row = self.get(user_id, event_id)
        if explanation is not None:
            object_json(explanation)
        if next_check_us is not None:
            integer(next_check_us)
        row.album_id, row.resolution_status = album_id, status
        row.resolution_json, row.next_check_us = explanation, next_check_us
        self.session.flush()
        return row

    def due(self, *, now_us, limit=100, user_id=None):
        """Select bounded unresolved work independently of source lifecycle.

        Completed imports and disconnected provider credentials do not hide retained
        pending events. Excluded and terminal-conflict events are not returned.

        Args:
            now_us: UTC epoch microseconds at which retry eligibility is evaluated.
            limit: Maximum rows to return, from 1 through 1000; defaults to 100.
            user_id: Optional profile filter; None includes all profiles.

        Returns:
            Events ordered by next-check time and then stable event ID.

        Raises:
            ValueError: The timestamp or batch limit is invalid.
        """
        integer(now_us); integer(limit)
        # Bound each recovery batch; the 100-row default is a batch size, not a
        # limit on how much pending work can eventually be recovered.
        if not 1 <= limit <= 1000:
            raise ValueError("Due batch must be bounded")
        query = select(SongEvent).where(SongEvent.excluded_from_completion == 0,
            SongEvent.resolution_status.in_(("pending", "no_match")),
            or_(SongEvent.next_check_us.is_(None), SongEvent.next_check_us <= now_us))
        if user_id is not None:
            query = query.where(SongEvent.user_id == user_id)
        return list(self.session.scalars(query.order_by(SongEvent.next_check_us, SongEvent.id).limit(limit)))
