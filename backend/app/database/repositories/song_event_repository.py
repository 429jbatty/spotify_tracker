"""Immutable reports, common playback identity and bounded due-work selection."""

from itertools import islice
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, object_json, submission_key
from backend.app.database.models import User
from backend.app.database.models.listening import IngestionSource, SongEvent, SubmittedMetadata
from .ingestion_source_repository import IngestionSourceRepository, SourceConflict
from .listening.acquisition_batch import WRITE_CHUNK_ROWS, stage_chunk, verify_replay
from .listening.backlog import actionable, outstanding, parked, ready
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

    def newest_from_source(self, user_id, source_id, *, since_us):
        """Return the most recent retained first-origin playback in an active period."""
        return self.session.scalar(select(func.max(SongEvent.listened_at_us)).where(
            SongEvent.user_id == user_id, SongEvent.ingestion_source_id == source_id,
            SongEvent.listened_at_us >= since_us,
        ))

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

    def replayed(self, user_id, source_id, item_key, replay_key, listened_at_us, payload,
                 *, native_replay_ignored_fields=frozenset()):
        """Find a source-key replay before resolving identity or hydrating names.

        Args:
            user_id: Owning profile.
            source_id: Receipt or connection identifier.
            item_key: Source-local item identifier.
            replay_key: Provider-native digest independent of receipt.
            listened_at_us: Normalized listening timestamp.
            payload: Original source report.
            native_replay_ignored_fields: Adapter fields ignored for distinct native replay items.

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
        verify_replay(vars(original), listened_at_us, payload, source_id=source_id, item_key=item_key, replay_key=replay_key,
                      native_replay_ignored_fields=native_replay_ignored_fields)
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

    def requested(self, user_id, event_ids, *, now_us):
        """One explicit recovery batch. Keep profile, terminal and backoff guards."""
        integer(user_id)
        if not 1 <= len(event_ids) <= 100:
            raise ValueError("Request between 1 and 100 specific plays")
        return list(self.session.scalars(outstanding(SongEvent).where(
            SongEvent.user_id == user_id, SongEvent.id.in_(event_ids), ready(now_us),
        ).order_by(SongEvent.listened_at_us, SongEvent.id)))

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
            Fresh work and due retries, interleaved by profile and live/import origin.

        Raises:
            ValueError: The timestamp or batch limit is invalid.
        """
        integer(now_us); integer(limit)
        # Bound each recovery batch; the 100-row default is a batch size, not a
        # limit on how much pending work can eventually be recovered.
        if not 1 <= limit <= 1000:
            raise ValueError("Due batch must be bounded")
        query = outstanding(SongEvent.id).where(actionable(), ready(now_us))
        if user_id is not None:
            query = query.where(SongEvent.user_id == user_id)
        if source_id is not None:
            query = query.where(SongEvent.ingestion_source_id == source_id)

        # Rank only IDs. Give each profile's live and import work a turn before
        # taking a second row from any one queue. Shuffle ties so a costly first
        # lookup cannot keep the same profile first every pass.
        live = SongEvent.ingestion_source_id.in_(
            select(IngestionSource.id).where(IngestionSource.kind == "connection")
        )
        preferred = sorted(set(preferred_ids))[-limit:]
        fresh_order = [SongEvent.id.in_(preferred).desc()] if preferred else []

        def candidates(is_retry):
            order = [SongEvent.next_check_us] if is_retry else fresh_order
            rank = func.row_number().over(
                partition_by=(SongEvent.user_id, live), order_by=(*order, SongEvent.id),
            )
            condition = SongEvent.next_check_us.is_not(None) if is_retry else SongEvent.next_check_us.is_(None)
            return list(self.session.scalars(query.where(condition).order_by(
                rank, *([] if is_retry else [live.desc()]), func.random(),
            ).limit(limit)))

        fresh, retries = candidates(False), candidates(True)
        reserve = min(len(retries), limit // 4)
        ids = fresh[:limit - reserve]
        ids.extend(retries[:limit - len(ids)])
        if not ids:
            return []
        rows = self.session.scalars(select(SongEvent).where(SongEvent.id.in_(ids)))
        by_id = {row.id: row for row in rows}
        return [by_id[key] for key in ids]

    def review_conflicts(self, user_id, source_id, *, limit=500):
        """Read actionable retained conflicts for a single owned source receipt."""
        return list(self.session.execute(select(SongEvent, SubmittedMetadata).join(
            SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id,
        ).where(SongEvent.user_id == user_id, SongEvent.ingestion_source_id == source_id,
                SongEvent.resolution_status == "conflict", SongEvent.excluded_from_completion == 0)
            .order_by(SongEvent.listened_at_us, SongEvent.id).limit(limit)))

    def dismiss_conflict(self, user_id, source_id, event_id):
        """Exclude one owned conflicting report while retaining its original evidence."""
        require_write(self.session)
        event = self.get(user_id, event_id)
        if (event.ingestion_source_id != source_id or event.resolution_status != "conflict"
                or event.excluded_from_completion):
            raise KeyError("Review conflict not found for receipt")
        event.excluded_from_completion = 1
        self.session.flush()

    def receipt_conflict_count(self, user_id, source_id):
        """Count retained conflicts for a legacy receipt without aggregating all outcomes."""
        return self.session.scalar(select(func.count()).select_from(SongEvent).where(
            SongEvent.user_id == user_id, SongEvent.ingestion_source_id == source_id,
            SongEvent.excluded_from_completion == 0, SongEvent.resolution_status == "conflict",
        ))

    def receipt_outcomes(self, user_id, source_id, *, now_us=None):
        """Count durable pending, conflicting and published evidence for a receipt."""
        from sqlalchemy import distinct, func
        from backend.app.database.models.listening import AttemptEvent, ListeningAlbumListen

        base = (SongEvent.user_id == user_id, SongEvent.ingestion_source_id == source_id,
                SongEvent.excluded_from_completion == 0)
        query = select(SongEvent.resolution_status, func.count())
        if now_us is not None:
            query = query.add_columns(
                func.count().filter(~parked(), ready(now_us)),
                func.count().filter(~parked(), SongEvent.next_check_us > now_us),
                func.count().filter(parked()),
                func.count().filter(func.json_extract(SongEvent.resolution_json, "$.reason").in_(
                    ("provider_unavailable", "provider_cooldown"),
                )),
            )
        rows = self.session.execute(query.where(*base).group_by(SongEvent.resolution_status)).all()
        states = {row[0]: row[1] for row in rows}
        listens = self.session.scalar(select(func.count(distinct(ListeningAlbumListen.id))).select_from(SongEvent)
            .join(AttemptEvent, AttemptEvent.event_id == SongEvent.id)
            .join(ListeningAlbumListen, ListeningAlbumListen.attempt_id == AttemptEvent.attempt_id)
            .where(*base, ListeningAlbumListen.user_id == user_id))
        if now_us is None:
            return states, listens or 0, None
        matching = {"resolved": states.get("resolved", 0), "ready": 0, "waiting": 0,
                    "parked": 0, "review": states.get("conflict", 0), "provider_delayed": False}
        for status, _, due, waiting, parked_count, delayed in rows:
            if status in {"pending", "no_match"}:
                matching["ready"] += due
                matching["waiting"] += waiting
                matching["parked"] += parked_count
                matching["provider_delayed"] |= bool(delayed)
        return states, listens or 0, matching

    def resolved_for_album(self, user_id, album_id):
        """Read eligible resolved reports in deterministic event-time order."""
        return list(self.session.execute(select(SongEvent, SubmittedMetadata).join(
            SubmittedMetadata, SubmittedMetadata.id == SongEvent.submitted_id,
        ).where(SongEvent.user_id == user_id, SongEvent.album_id == album_id,
                SongEvent.resolution_status == "resolved", SongEvent.excluded_from_completion == 0)
            .order_by(SongEvent.listened_at_us, SongEvent.replay_key)))

    def history_overlap_boundaries(self, user_id, album_id):
        """Read durable history-conflict prefixes, including owner-dismissed reports."""
        rows = self.session.scalars(select(SongEvent.resolution_json).where(
            SongEvent.user_id == user_id, SongEvent.album_id == album_id,
            SongEvent.resolution_status == "conflict"))
        return {tuple((value["window_start_us"], value["crossing_us"]))
                for explanation in rows if isinstance(explanation, dict)
                if isinstance((value := explanation.get("legacy_overlap") or explanation.get("manual_overlap")), dict)
                and type(value.get("window_start_us")) is int and type(value.get("crossing_us")) is int}

    def exclude_unpublished(self, user_id, event_ids):
        """Exclude owned legacy-review evidence without changing sealed history.

        Returns affected profile/album pairs for a same-transaction window rebuild.
        """
        from backend.app.database.models.listening import AlbumAttempt, AttemptEvent
        require_write(self.session)
        if not event_ids:
            return set()
        sealed_ids = select(AttemptEvent.event_id).join(AlbumAttempt, AlbumAttempt.id == AttemptEvent.attempt_id).where(
            AttemptEvent.user_id == user_id, AlbumAttempt.published_at_us.is_not(None))
        rows = list(self.session.scalars(select(SongEvent).where(
            SongEvent.user_id == user_id, SongEvent.id.in_(event_ids), SongEvent.id.not_in(sealed_ids))))
        pairs = {(user_id, row.album_id) for row in rows if row.album_id is not None}
        for row in rows:
            row.excluded_from_completion = 1
        self.session.flush()
        return pairs
