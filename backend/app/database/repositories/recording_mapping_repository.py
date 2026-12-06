"""Recording mapping persistence; transport failures are not negative matches."""

from dataclasses import dataclass

from sqlalchemy import distinct, func, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, uuid_text
from backend.app.database.models.listening import RecordingAutoMapping, RecordingManualMapping
from .listening.transaction import require_write

# Retry schedules use UTC epoch microseconds; one day is 24 * 60 * 60 seconds.
DAY_US = 86_400_000_000


@dataclass(frozen=True)
class RecordingState:
    """Detached mapping inputs used to fence off-lock recording work."""

    own: str | None
    automatic: str | None
    match_type: str | None
    next_check_us: int | None
    miss_count: int
    updated_at_us: int | None
    community: str | None

    def selected(self, supplied_mbid=None, *, automatic=None):
        """Return the selected MBID and its provenance in precedence order.

        Args:
            supplied_mbid: Explicit source recording claim, taking precedence over saved mappings.
            automatic: Fresh independently verified automatic recording override, if present.
        """
        for mbid, basis in (
            (supplied_mbid, "supplied"), (self.own, "personal"),
            (automatic or self.automatic, "automatic"), (self.community, "community"),
        ):
            if mbid:
                return mbid, basis
        return None, None


class RecordingMappingRepository:
    """Store shared automatic matches and profile-specific recording corrections."""

    def __init__(self, session):
        """Bind recording-map operations to a caller-owned session.

        Args:
            session: SQLAlchemy session for reads and listening_write mutations.
        """
        self.session = session

    def record_auto(self, submitted_id, *, recording_mbid, match_type, now_us):
        """Upsert an automatic recording result and genuine-miss retry schedule.

        Use no_match only for a completed search with no match, not transport failures.
        Consecutive misses back off from one day to at most 32 days; a match resets them.

        Args:
            submitted_id: Shared submitted-metadata UUID.
            recording_mbid: Matched recording UUID, or None for a genuine no-match result.
            match_type: Match-method/status label accepted by the mapping schema.
            now_us: Result time in UTC epoch microseconds.

        Raises:
            ValueError: UUIDs or timestamp are invalid.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        uuid_text(submitted_id); integer(now_us)
        if recording_mbid is not None:
            uuid_text(recording_mbid)
        prior = self.session.get(RecordingAutoMapping, submitted_id)
        misses = (prior.miss_count if prior and prior.match_type == "no_match" else 0) + 1 if match_type == "no_match" else 0
        # Genuine misses retry after 1, 2, 4, 8, 16, then 32 days; cap the exponent
        # before exponentiation so an arbitrarily long miss history stays cheap.
        next_check = now_us + min(2 ** min(misses - 1, 5), 32) * DAY_US if misses else None
        stmt = insert(RecordingAutoMapping).values(submitted_id=submitted_id, recording_mbid=recording_mbid,
            match_type=match_type, updated_at_us=now_us, next_check_us=next_check, miss_count=misses)
        self.session.execute(stmt.on_conflict_do_update(index_elements=["submitted_id"],
            set_={key: getattr(stmt.excluded, key) for key in
                  ("recording_mbid", "match_type", "updated_at_us", "next_check_us", "miss_count")}))
        if prior:
            self.session.expire(prior)
        self.session.flush()

    def record_manual(self, user_id, submitted_id, *, recording_mbid, now_us):
        """Upsert one profile's recording correction without changing other votes.

        Args:
            user_id: Profile making the correction.
            submitted_id: Shared submitted-metadata UUID.
            recording_mbid: Selected recording UUID.
            now_us: Correction time in UTC epoch microseconds.

        Raises:
            ValueError: UUIDs or timestamp are invalid.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        uuid_text(submitted_id); uuid_text(recording_mbid); integer(now_us)
        prior = self.session.get(RecordingManualMapping, (user_id, submitted_id))
        stmt = insert(RecordingManualMapping).values(user_id=user_id, submitted_id=submitted_id,
            recording_mbid=recording_mbid, updated_at_us=now_us)
        self.session.execute(stmt.on_conflict_do_update(index_elements=["user_id", "submitted_id"],
            set_={"recording_mbid": stmt.excluded.recording_mbid, "updated_at_us": now_us}))
        if prior:
            self.session.expire(prior)
        self.session.flush()

    def recording_for(self, user_id, submitted_id, *, supplied_mbid=None):
        """Choose a recording using supplied, personal, automatic, then community evidence.

        Community fallback requires agreement by at least three distinct profiles.
        Ties prefer more votes, then the most recent correction, then stable UUID order.

        Args:
            user_id: Profile whose own correction takes precedence over shared mappings.
            submitted_id: Shared submitted-metadata UUID to resolve.
            supplied_mbid: Optional trusted supplied recording UUID with highest precedence.

        Returns:
            Selected recording UUID, or None when no supported mapping exists.

        Raises:
            ValueError: A supplied UUID is not canonical.
        """
        if supplied_mbid is not None:
            return uuid_text(supplied_mbid)
        return self.state(user_id, submitted_id).selected()[0]

    def state(self, user_id, submitted_id):
        """Capture personal, automatic and consensus inputs for an owned event.

        Args:
            user_id: Optional profile scope for due-work selection.
            submitted_id: Normalized submitted-song identity shared across repeated plays.
        """
        own = self.session.get(RecordingManualMapping, (user_id, submitted_id))
        auto = self.session.get(RecordingAutoMapping, submitted_id)
        # Three distinct profiles provide the adopted community-consensus minimum;
        # repeated edits by one profile remain only one vote.
        votes = func.count(distinct(RecordingManualMapping.user_id))
        community = None
        if not (own or (auto and auto.recording_mbid)):
            community = self.session.scalar(select(RecordingManualMapping.recording_mbid)
                .where(RecordingManualMapping.submitted_id == submitted_id)
                .group_by(RecordingManualMapping.recording_mbid).having(votes >= 3)
                .order_by(votes.desc(), func.max(RecordingManualMapping.updated_at_us).desc(),
                          RecordingManualMapping.recording_mbid).limit(1))
        return RecordingState(own.recording_mbid if own else None, auto.recording_mbid if auto else None,
                              auto.match_type if auto else None, auto.next_check_us if auto else None,
                              auto.miss_count if auto else 0, auto.updated_at_us if auto else None, community)
