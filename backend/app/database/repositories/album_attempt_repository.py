"""Pinned references, working links and derived progress. No grouping heuristic."""

from copy import deepcopy

from sqlalchemy import delete, select

from backend.app.database.listening_validation import integer, nonblank, track_positions, uuid_text
from backend.app.database.models.listening import AlbumAttempt, AttemptEvent, ListeningAlbum
from backend.app import listening_rules
from .listening.progress import album_attempt_progress, overlaps_working_window
from .listening.transaction import require_write
from .listening_catalog_repository import ListeningCatalogRepository


class AlbumAttemptRepository:
    """Own one profile's working windows, pinned references, credits and progress."""

    def __init__(self, session, user_id):
        """Bind attempt operations to one profile and caller-owned session.

        Args:
            session: SQLAlchemy session for the current unit of work.
            user_id: Profile whose attempts may be accessed.
        """
        self.session, self.user_id = session, user_id

    def require(self, attempt_id):
        """Load an attempt belonging to this profile.

        Args:
            attempt_id: Stable attempt identifier.

        Returns:
            The owned attempt.

        Raises:
            KeyError: The attempt is missing or belongs to another profile.
        """
        row = self.session.scalar(select(AlbumAttempt).where(AlbumAttempt.id == attempt_id,
                                                           AlbumAttempt.user_id == self.user_id))
        if row is None:
            raise KeyError("Attempt not found for profile")
        return row

    def working_references(self, group_mbid, listened_at_us):
        """Read working windows that can contain or be reanchored by this event.

        Args:
            group_mbid: Candidate shared release group.
            listened_at_us: Event time rather than the worker's current clock.

        Returns:
            All overlapping unpublished attempts in chronological order.
        """
        return list(self.session.scalars(select(AlbumAttempt).join(
            ListeningAlbum, ListeningAlbum.id == AlbumAttempt.album_id,
        ).where(
            AlbumAttempt.user_id == self.user_id,
            ListeningAlbum.release_group_mbid == group_mbid,
            AlbumAttempt.published_at_us.is_(None),
            AlbumAttempt.window_start_us <= listened_at_us + listening_rules.WINDOW_US,
            overlaps_working_window(listened_at_us),
        ).order_by(AlbumAttempt.window_start_us, AlbumAttempt.id)))

    def create(self, album_id, *, start_us, now_us, rule_version):
        """Create an unpublished attempt pinned to the current standard reference.

        Requires listening_write; the caller commits the surrounding unit of work.

        Args:
            album_id: Accessible, identified Album release-group row.
            start_us: First credited play time in UTC epoch microseconds.
            now_us: Creation time in UTC epoch microseconds.
            rule_version: Version of the completion rules used for this attempt.

        Returns:
            The flushed attempt with a pinned release and copied tracklist.

        Raises:
            ValueError: The album or its standard completion reference is invalid.
            KeyError: The album is not accessible to this profile.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(start_us); integer(now_us); nonblank(rule_version)
        album = ListeningCatalogRepository(self.session).get(album_id, user_id=self.user_id)
        if album.release_group_mbid is None or str(album.metadata_json.get("primary_type", "")).lower() != "album":
            raise ValueError("Automatic attempt requires a verified Album group")
        release, tracklist = album.release_mbid, album.tracklist_json
        uuid_text(release); track_positions(tracklist)
        row = AlbumAttempt(user_id=self.user_id, album_id=album_id, release_mbid=release,
            tracklist_json=deepcopy(tracklist), rule_version=rule_version, window_start_us=start_us,
            window_end_us=start_us + listening_rules.WINDOW_US, created_at_us=now_us)
        self.session.add(row); self.session.flush()
        return row

    def repin_for_publication(self, row, *, now_us):
        """Rule versions are immutable. Carry the exact working reference into a new row."""
        require_write(self.session)
        if row.user_id != self.user_id or row.published_at_us is not None:
            raise ValueError("Expected an owned working attempt")
        replacement = AlbumAttempt(user_id=self.user_id, album_id=row.album_id, release_mbid=row.release_mbid,
            tracklist_json=row.tracklist_json, rule_version=listening_rules.RULE_VERSION,
            window_start_us=row.window_start_us, window_end_us=row.window_end_us, created_at_us=now_us)
        self.session.add(replacement)
        self.session.flush()
        self.delete_working(row.id)
        return replacement

    def replace_matches(self, attempt_id, matches, *, start_us=None):
        """Replace all credits on an unpublished attempt, optionally reanchoring it.

        The delete and replacement inserts share the caller's listening_write transaction;
        SQLite constraints also enforce event ownership and working-window eligibility.

        Args:
            attempt_id: Owned working attempt to update.
            matches: Iterable of event_id, disc_position, track_position, and match_method objects.
            start_us: Replacement first-play timestamp, or None to retain the current bounds.

        Raises:
            ValueError: Credits are malformed, repeated, ineligible, or already published.
            KeyError: The attempt is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        row = self.require(attempt_id)
        if row.published_at_us is not None:
            raise ValueError("Published matches are immutable")
        matches = list(matches)
        positions = track_positions(row.tracklist_json)
        seen_events, seen_positions = set(), set()
        for match in matches:
            if not isinstance(match, dict) or set(match) != {"event_id", "disc_position", "track_position", "match_method"}:
                raise ValueError("Invalid credited-event fields")
            integer(match["event_id"])
            if match["match_method"] not in ("position", "recording", "title"):
                raise ValueError("Invalid match method")
            slot = (integer(match["disc_position"]), integer(match["track_position"]))
            if slot not in positions or not positions[slot].get("eligible", True):
                raise ValueError("Ineligible or missing reference position")
            if slot in seen_positions or match["event_id"] in seen_events:
                raise ValueError("One event and one position per credit")
            seen_positions.add(slot); seen_events.add(match["event_id"])
        self.session.execute(delete(AttemptEvent).where(AttemptEvent.attempt_id == attempt_id,
                                                       AttemptEvent.user_id == self.user_id))
        if start_us is not None:
            row.window_start_us = integer(start_us)
            row.window_end_us = start_us + listening_rules.WINDOW_US
            self.session.flush()
        for match in matches:
            self.session.add(AttemptEvent(attempt_id=attempt_id, user_id=self.user_id, **match))
        self.session.flush()

    def progress(self, attempt_id, *, as_of_us):
        """Derive progress from the pinned tracklist and credited song events.

        Args:
            attempt_id: Owned attempt to inspect.
            as_of_us: UTC epoch microseconds used to classify an unpublished window as expired.

        Returns:
            An AttemptProgress value; no stored counter is updated.

        Raises:
            KeyError: The attempt is missing or inaccessible.
            ValueError: as_of_us is not an integer.
        """
        integer(as_of_us)
        return album_attempt_progress(self.session, self.user_id, attempt_id, as_of_us=as_of_us)

    def delete_working(self, attempt_id):
        """Delete an unpublished attempt and its event-position credits.

        Args:
            attempt_id: Owned working attempt to delete.

        Raises:
            ValueError: The attempt has published evidence.
            KeyError: The attempt is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        row = self.require(attempt_id)
        if row.published_at_us is not None:
            raise ValueError("Published evidence can only be erased with the profile")
        self.session.execute(delete(AttemptEvent).where(AttemptEvent.attempt_id == attempt_id,
                                                       AttemptEvent.user_id == self.user_id))
        self.session.delete(row); self.session.flush()


    def for_album(self, album_id):
        """Read this profile's sealed and working windows in event-time order."""
        return list(self.session.scalars(select(AlbumAttempt).where(
            AlbumAttempt.user_id == self.user_id, AlbumAttempt.album_id == album_id,
        ).order_by(AlbumAttempt.window_start_us, AlbumAttempt.id)))

    def clear_working_matches(self, rows):
        """Clear credits from selected working windows before redistribution."""
        require_write(self.session)
        ids = [row.id for row in rows]
        if ids:
            self.session.execute(delete(AttemptEvent).where(AttemptEvent.user_id == self.user_id,
                                                            AttemptEvent.attempt_id.in_(ids)))
            self.session.flush()
