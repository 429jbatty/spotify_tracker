"""Target membership and completed history; no album merging or reassignment."""

from backend.app.listening_rules import can_start, required_tracks

from sqlalchemy import delete, select, update

from backend.app.database.listening_validation import integer, object_json, track_positions
from backend.app.database.models.listening import (
    AlbumAttempt, AttemptEvent, IngestionSource, ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum, SongEvent, SubmittedMetadata,
)
from .album_records import library_record
from .listening.legacy_guard import check_legacy_guard
from .listening.transaction import require_write
from .album_attempt_repository import AlbumAttemptRepository
from .listening_catalog_repository import ListeningCatalogRepository


class ListeningLibraryRepository:
    """Own one profile's membership and completed-history publication/removal."""

    def __init__(self, session, user_id):
        """Bind library operations to one profile and caller-owned session.

        Args:
            session: SQLAlchemy session for the current unit of work.
            user_id: Profile whose membership and history may be accessed.
        """
        self.session, self.user_id = session, user_id

    def membership(self, album_id):
        """Find an album membership belonging to this profile.

        Args:
            album_id: Stable album identifier.

        Returns:
            The membership row, or None when absent.
        """
        return self.session.scalar(select(ListeningUserAlbum).where(ListeningUserAlbum.user_id == self.user_id,
                                                                   ListeningUserAlbum.album_id == album_id))

    def require_member(self, album_id):
        """Read the owned membership and its accessible catalog album together."""
        membership = self.membership(album_id)
        if membership is None:
            raise KeyError("Album not found in profile library")
        return ListeningCatalogRepository(self.session).get(album_id, user_id=self.user_id), membership

    def member_albums(self):
        """List catalog albums already in this profile's library."""
        return list(self.session.scalars(select(ListeningAlbum).join(
            ListeningUserAlbum, ListeningUserAlbum.album_id == ListeningAlbum.id,
        ).where(ListeningUserAlbum.user_id == self.user_id).order_by(ListeningAlbum.id)))

    def members_with_albums(self):
        """Load owned membership and album identities for an off-lock action fence."""
        return self.session.execute(select(ListeningAlbum, ListeningUserAlbum).join(
            ListeningUserAlbum, ListeningUserAlbum.album_id == ListeningAlbum.id,
        ).where(ListeningUserAlbum.user_id == self.user_id)).all()

    def listens_for(self, album_id):
        """Return owned listens in chronological order for the album response."""
        return list(self.session.scalars(select(ListeningAlbumListen).where(
            ListeningAlbumListen.user_id == self.user_id, ListeningAlbumListen.album_id == album_id,
        ).order_by(ListeningAlbumListen.listened_at_us, ListeningAlbumListen.id)))

    def record(self, album_id):
        """Project the owned membership and its current history."""
        album, membership = self.require_member(album_id)
        return library_record(album, membership, self.listens_for(album_id),
                              entry_source=self.entry_source(membership))

    def entry_source(self, membership, *, sources=None):
        """Read first-addition provenance from the profile membership.

        Args:
            membership: Owned library membership.
            sources: Optional map of prefetched owned ingestion sources.
        """
        origin = membership.initial_origin_json
        if origin["kind"] == "manual":
            return "manual"
        if origin["kind"] == "legacy":
            return None
        ids = origin["source_ids"]
        if sources is None:
            sources = {row.id: row for row in self.session.execute(select(
                IngestionSource.id, IngestionSource.provider, IngestionSource.kind,
            ).where(
                IngestionSource.user_id == self.user_id, IngestionSource.id.in_(ids),
            ))}
        labels = {
            ("spotify", "connection"): "spotify_sync",
            ("spotify", "import"): "spotify_import",
            ("lastfm", "import"): "lastfm_import",
        }
        return ", ".join(sorted({
            labels.get((sources[source_id].provider, sources[source_id].kind), sources[source_id].provider)
            for source_id in ids if source_id in sources
        })) or "unknown"

    def require_listen(self, album_id, listen_id):
        """Find a listen by ID scoped to both the current profile and album."""
        row = self.session.scalar(select(ListeningAlbumListen).where(
            ListeningAlbumListen.id == listen_id, ListeningAlbumListen.user_id == self.user_id,
            ListeningAlbumListen.album_id == album_id,
        ))
        if row is None:
            raise KeyError("Listen not found for album")
        return row

    def edit_listen(self, album_id, listen_id, *, listened_at_us, display, precision):
        """Edit manual/legacy history while preserving original legacy provenance.

        Args:
            album_id: Stable album ID expected by the caller.
            listen_id: Owned listen selected for editing.
            listened_at_us: New sortable UTC time.
            display: Owner-entered date or timestamp, for edited legacy history.
            precision: Whether the owner supplied a calendar date or an instant.
        """
        require_write(self.session)
        row = self.require_listen(album_id, listen_id)
        if row.source == "automatic":
            raise ValueError("An automatic listen retains its recorded completion time.")
        row.listened_at_us = integer(listened_at_us)
        if row.source == "legacy":
            row.legacy_context_json = {**row.legacy_context_json, "edited_listened_at": display,
                                       "edited_precision": precision}
        self.session.flush()

    def merge(self, source_id, target_id):
        """Reject reassignment of this profile's listening history between albums."""
        raise ValueError("Album merging is unavailable.")

    def ensure(self, album_id, *, now_us, origin):
        """Create a membership once without replacing its initial provenance.

        Args:
            album_id: Album accessible to this profile.
            now_us: Initial addition time in UTC epoch microseconds for a new membership.
            origin: Manual origin or ingestion origin with owned source_ids.

        Returns:
            The existing or newly flushed membership.

        Raises:
            ValueError: A new membership has malformed or cross-profile provenance.
            KeyError: The album is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        ListeningCatalogRepository(self.session).get(album_id, user_id=self.user_id)
        prior = self.membership(album_id)
        if prior:
            return prior
        object_json(origin); integer(now_us)
        if origin.get("kind") == "ingestion":
            ids = origin.get("source_ids")
            if (not isinstance(ids, list) or not ids
                    or any(not isinstance(value, int) or isinstance(value, bool) or value <= 0 for value in ids)
                    or len(ids) != len(set(ids))):
                raise ValueError("Origin needs distinct source IDs")
            found = set(self.session.scalars(select(IngestionSource.id).where(IngestionSource.user_id == self.user_id,
                                                                             IngestionSource.id.in_(ids))))
            if found != set(ids):
                raise ValueError("Origin belongs to another profile or is missing")
        elif origin != {"kind": "manual"}:
            raise ValueError("Legacy origins are migration-only")
        row = ListeningUserAlbum(user_id=self.user_id, album_id=album_id, your_tags=[], added_at_us=now_us,
                                 initial_origin_json=origin)
        self.session.add(row); self.session.flush()
        return row

    def manual_listen(self, album_id, *, listened_at_us, now_us):
        """Add an explicit manual listen without requiring song-event evidence.

        Args:
            album_id: Accessible album to add to this profile's history.
            listened_at_us: Owner-selected listening time in UTC epoch microseconds.
            now_us: Addition time used if library membership must be created.

        Returns:
            The flushed manual listen; intentionally repeated manual entries are allowed.

        Raises:
            ValueError: Timestamp or newly required membership provenance is invalid.
            KeyError: The album is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(listened_at_us)
        self.ensure(album_id, now_us=now_us, origin={"kind": "manual"})
        row = ListeningAlbumListen(user_id=self.user_id, album_id=album_id, listened_at_us=listened_at_us,
                                   source="manual", attempt_id=None, legacy_context_json=None)
        self.session.add(row); self.session.flush()
        return row

    def remove_listen(self, listen_id, *, now_us):
        """Remove an owned listen and prevent its automatic evidence resurfacing.

        For automatic history, retain the sealed attempt, mark it removed, and exclude
        its credited events. All changes share the caller's listening_write transaction.

        Args:
            listen_id: Owned listen identifier.
            now_us: Removal time in UTC epoch microseconds.

        Raises:
            KeyError: The listen is missing or belongs to another profile.
            ValueError: Removal time is invalid or precedes automatic publication.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(now_us)
        row = self.session.scalar(select(ListeningAlbumListen).where(ListeningAlbumListen.id == listen_id,
                                                                   ListeningAlbumListen.user_id == self.user_id))
        if row is None:
            raise KeyError("Listen not found for profile")
        # Retain published evidence for explanation while making deletion final:
        # those plays cannot generate the same automatic listen on a later retry.
        if row.source == "automatic":
            attempt = self.session.get(AlbumAttempt, row.attempt_id)
            if now_us < attempt.published_at_us:
                raise ValueError("Removal precedes publication")
            ids = select(AttemptEvent.event_id).where(AttemptEvent.attempt_id == row.attempt_id,
                                                    AttemptEvent.user_id == self.user_id)
            self.session.execute(update(SongEvent).where(SongEvent.id.in_(ids), SongEvent.user_id == self.user_id)
                                 .values(excluded_from_completion=1))
            attempt.removed_at_us = now_us
            self.session.flush()
        self.session.delete(row); self.session.flush()

    def remove_membership(self, album_id, *, now_us):
        """Remove an album membership and all its listens for this profile.

        Automatic evidence is excluded through remove_listen. Shared album metadata
        and other profiles' memberships/history are retained.

        Args:
            album_id: Owned membership's stable album identifier.
            now_us: Removal time in UTC epoch microseconds.

        Raises:
            KeyError: The membership is missing.
            ValueError: A contained automatic listen cannot be removed at now_us.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        membership = self.membership(album_id)
        if membership is None:
            raise KeyError("Membership not found for profile")
        ids = list(self.session.scalars(select(ListeningAlbumListen.id).where(ListeningAlbumListen.user_id == self.user_id,
                                                                            ListeningAlbumListen.album_id == album_id)))
        for listen_id in ids:
            self.remove_listen(listen_id, now_us=now_us)
        self.session.delete(membership); self.session.flush()

    def records(self):
        """Read this profile's library indexed by stable album identity.

        Returns:
            Dictionary keyed by album ID, preserving same-name albums as separate rows.
        """
        return {row.album_id: row for row in self.session.scalars(select(ListeningUserAlbum)
                .where(ListeningUserAlbum.user_id == self.user_id).order_by(ListeningUserAlbum.album_id))}

    def publish_automatic(self, attempt_id, *, now_us):
        """Publish one qualifying credited prefix and ensure library membership.

        Requires listening_write so membership, sealed evidence, and the listen commit
        atomically. Removed history cannot be recreated by retrying publication.

        Args:
            attempt_id: Owned attempt whose first qualifying prefix is fully credited.
            now_us: Publication time in UTC epoch microseconds.

        Returns:
            The new automatic listen, or its existing row on an idempotent retry.

        Raises:
            ValueError: Coverage, prefix bounds, repeat rules, or album type are invalid.
            LegacyOverlap: Frozen legacy evidence may already represent this performance.
            KeyError: The attempt or album is inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(now_us)
        attempts = AlbumAttemptRepository(self.session, self.user_id)
        row = attempts.require(attempt_id)
        existing = self.session.scalar(select(ListeningAlbumListen).where(ListeningAlbumListen.attempt_id == attempt_id,
                                                                         ListeningAlbumListen.user_id == self.user_id))
        if row.published_at_us is not None:
            if existing and row.removed_at_us is None:
                return existing
            raise ValueError("Removed published history cannot be recreated")
        progress = attempts.progress(attempt_id, as_of_us=now_us)
        required = required_tracks(progress.eligible_tracks)
        links = self.session.execute(select(AttemptEvent, SongEvent).join(SongEvent, SongEvent.id == AttemptEvent.event_id)
            .where(AttemptEvent.attempt_id == attempt_id, AttemptEvent.user_id == self.user_id)
            .order_by(SongEvent.listened_at_us, SongEvent.replay_key)).all()
        if not progress.qualifies or len(links) != progress.matched_tracks or progress.matched_tracks != required:
            raise ValueError("Publish only the first qualifying credited prefix")
        if links[0][1].listened_at_us != row.window_start_us:
            raise ValueError("Window starts at its first credited eligible play")
        # Equality matters: simultaneous windows cannot count the same performance twice.
        previous = self.session.scalar(select(AlbumAttempt).where(AlbumAttempt.user_id == self.user_id,
            AlbumAttempt.album_id == row.album_id, AlbumAttempt.published_at_us.is_not(None),
            AlbumAttempt.window_start_us <= row.window_start_us).order_by(AlbumAttempt.window_start_us.desc()).limit(1))
        if previous:
            crossing = attempts.progress(previous.id, as_of_us=now_us).crossing_us
            eligible = [slot for slot, track in track_positions(row.tracklist_json).items() if track.get("eligible", True)]
            position = (links[0][0].disc_position, links[0][0].track_position)
            if not can_start(row.window_start_us, position, min(eligible), previous.window_end_us, crossing):
                raise ValueError("Cannot start within a sealed prefix or without a first-position restart")
        album = ListeningCatalogRepository(self.session).get(row.album_id, user_id=self.user_id)
        if str(album.metadata_json.get("primary_type", "")).lower() != "album":
            raise ValueError("Automatic publication requires an Album group")
        provider_ids = {
            value for _, event in links
            if isinstance(value := event.original_report_json.get("supplied_ids", {}).get("spotify", {}).get("album_id"), str)
            and value.isascii() and value.isalnum() and len(value) <= 64
        }
        # Source edition labels help detect old history, but never rewrite catalog names.
        reported_names = self.session.execute(select(SubmittedMetadata.artist, SubmittedMetadata.release_name).where(
            SubmittedMetadata.id.in_({event.submitted_id for _, event in links}))).all()
        check_legacy_guard(self.session, self.user_id, album, row.window_start_us, progress.crossing_us,
                           provider_album_ids=provider_ids, reported_names=reported_names)
        self.ensure(row.album_id, now_us=now_us,
                       origin={"kind": "ingestion", "source_ids": sorted({event.ingestion_source_id for _, event in links})})
        row.published_at_us = integer(now_us)
        self.session.flush()
        listen = ListeningAlbumListen(user_id=self.user_id, album_id=row.album_id, source="automatic",
                                      listened_at_us=progress.crossing_us, attempt_id=row.id, legacy_context_json=None)
        self.session.add(listen); self.session.flush()
        return listen
