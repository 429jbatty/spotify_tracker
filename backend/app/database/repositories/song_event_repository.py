"""Immutable reports, common playback identity and bounded due-work selection."""

from itertools import islice
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, object_json, submission_key
from backend.app.database.models import User
from backend.app.database.models.listening import SongEvent, SubmittedMetadata
from .ingestion_source_repository import IngestionSourceRepository, SourceConflict
from .listening.acquisition_batch import WRITE_CHUNK_ROWS, stage_chunk, verify_replay
from .listening.transaction import require_write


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

    def resolution_inputs(self, event):
        """Return the immutable song identity and active profile for a retained event.

        Args:
            event: Retained SongEvent ORM row whose submitted identity and profile are needed.
        """
        return self.session.execute(select(SubmittedMetadata, User).select_from(SongEvent).join(
            SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id,
        ).join(User, User.id == SongEvent.user_id).where(
            SongEvent.id == event.id, SongEvent.user_id == event.user_id, User.is_active.is_(True),
        )).one_or_none()

    def replayed(self, user_id, source_id, item_key, replay_key, listened_at_us, payload):
        """Find a source-key replay before resolving identity or hydrating names.

        Args:
            user_id: Owning profile.
            source_id: Receipt or connection identifier.
            item_key: Source-local item identifier.
            replay_key: Provider-native digest independent of receipt.
            listened_at_us: Normalized listening timestamp.
            payload: Original source report.

        Returns:
            The retained song event, or None if neither native key was seen.

        Raises:
            SourceConflict: A stable key contradicts an existing original.
        """
        replay = self.session.scalar(select(SongEvent).where(
            SongEvent.user_id == user_id, SongEvent.replay_key == replay_key,
        ))
        local = self.session.scalar(select(SongEvent).where(
            SongEvent.user_id == user_id, SongEvent.ingestion_source_id == source_id, SongEvent.item_key == item_key,
        ))
        if replay is not None and local is not None and replay.id != local.id:
            raise SourceConflict("Stable source key conflicts with original report")
        original = replay or local
        if original is None:
            return None
        verify_replay(vars(original), listened_at_us, payload)
        return original

    def stage_batch(self, source, reports, *, now_us):
        """Stage ordered reports against the still-active source in bounded SQL chunks.

        Args:
            source: Source already fenced inside the current listening write.
            reports: Iterable of validated repository inputs in acquisition order.
            now_us: UTC epoch microseconds at acquisition.
        """
        require_write(self.session)
        owned = IngestionSourceRepository(self.session).require_acquiring(source.user_id, source.id)
        outcomes, retained = [], set()
        remaining = iter(reports)
        while chunk := list(islice(remaining, WRITE_CHUNK_ROWS)):
            chunk_outcomes, chunk_retained = stage_chunk(self.session, owned, chunk, now_us=now_us)
            outcomes.extend(chunk_outcomes)
            retained.update(chunk_retained)
        return outcomes, retained

    def playback_exists(self, user_id, listened_at_us, identity_key):
        """Check the provider-neutral playback key without creating an identity.

        Args:
            user_id: Owning profile.
            listened_at_us: Normalized listening timestamp.
            identity_key: Digest of five submitted fields.
        """
        return self.session.scalar(select(SongEvent.id).join(SubmittedMetadata).where(
            SongEvent.user_id == user_id, SongEvent.listened_at_us == listened_at_us,
            SubmittedMetadata.identity_key == identity_key,
        )) is not None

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

    def due(self, *, now_us, limit=100, user_id=None, source_id=None, preferred_ids=()):
        """Select bounded unresolved work independently of source lifecycle.

        Completed imports and disconnected provider credentials do not hide retained
        pending events. Excluded and terminal-conflict events are not returned.

        Args:
            now_us: UTC epoch microseconds at which retry eligibility is evaluated.
            limit: Maximum rows to return, from 1 through 1000; defaults to 100.
            user_id: Optional profile filter; None includes all profiles.
            source_id: Optional first-origin filter, used to resume an import.
            preferred_ids: In-memory current-acquisition IDs to consider before backlog.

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
        query = select(SongEvent).join(User, User.id == SongEvent.user_id).where(
            User.is_active.is_(True), SongEvent.excluded_from_completion == 0,
            SongEvent.resolution_status.in_(("pending", "no_match")),
            or_(SongEvent.next_check_us.is_(None), SongEvent.next_check_us <= now_us))
        if user_id is not None:
            query = query.where(SongEvent.user_id == user_id)
        ordered = query.order_by(SongEvent.next_check_us, SongEvent.id)
        backlog = ordered.where(SongEvent.ingestion_source_id == source_id) if source_id is not None else ordered
        # A SQLite parameter-bounded priority selection avoids forcing new plays
        # through an oldest-first drain of migrated rows.
        preferred_ids = sorted(set(preferred_ids))[-limit:]
        if not preferred_ids:
            return list(self.session.scalars(backlog.limit(limit)))
        preferred = list(self.session.scalars(ordered.where(SongEvent.id.in_(preferred_ids)).limit(limit)))
        remaining = limit - len(preferred)
        if remaining:
            preferred.extend(self.session.scalars(
                backlog.where(SongEvent.id.not_in(preferred_ids)).limit(remaining)
            ))
        return preferred
