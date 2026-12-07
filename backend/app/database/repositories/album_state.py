"""Read current profile state and completed history from the listening model."""

from collections import defaultdict

from sqlalchemy import select

from backend.app.database.models import UserSpotifyCredentials
from backend.app.database.models.listening import (
    AlbumAttempt, IngestionSource, ListeningAlbum, ListeningAlbumListen, ListeningUserAlbum,
)

from .album_records import iso_time, library_record
from .listening.progress import album_attempt_progress
from .listening_library_repository import ListeningLibraryRepository


class AlbumStateRepository:
    """Project one library using stable album IDs for records and recent references."""

    def __init__(self, session, user_id):
        self.session = session
        self.user_id = user_id

    def load(self, *, as_of_us, include_private=False):
        """Return album dictionaries and owned current attempt progress.

        Args:
            as_of_us: Current UTC time for classifying active windows.
            include_private: Expose unresolved rows and progress only to their owner.
        """
        rows = self.session.execute(
            select(ListeningAlbum, ListeningUserAlbum)
            .join(ListeningUserAlbum, ListeningUserAlbum.album_id == ListeningAlbum.id)
            .where(ListeningUserAlbum.user_id == self.user_id)
            .where(ListeningAlbum.owner_user_id.is_(None) if not include_private
                   else ListeningAlbum.owner_user_id.is_(None) | (ListeningAlbum.owner_user_id == self.user_id))
            .order_by(ListeningAlbum.id)
        ).all()
        completed, latest = self._completed(rows)
        return {
            "last_checked": self._last_checked() if include_private else None,
            "albums_in_progress": self._current_attempts(as_of_us) if include_private else {},
            "completed_albums": completed,
            "most_recently_listened": latest,
        }

    def _completed(self, rows):
        """Build display records from scoped history and provenance reads.

        Args:
            rows: Album and membership pairs visible to the current reader.

        Returns:
            Album records keyed by ID and the ten most recently listened album IDs.
        """
        listens = defaultdict(list)
        recent = {}
        membership_ids = {album.id for album, _ in rows}
        if rows:
            visible_listens = select(ListeningAlbumListen).join(ListeningAlbum, ListeningAlbum.id == ListeningAlbumListen.album_id)
            if all(album.owner_user_id is None for album, _ in rows):
                visible_listens = visible_listens.where(ListeningAlbum.owner_user_id.is_(None))
            records = self.session.scalars(visible_listens.where(ListeningAlbumListen.user_id == self.user_id)
                                          .order_by(ListeningAlbumListen.listened_at_us, ListeningAlbumListen.id))
            for listen in records:
                if listen.album_id in membership_ids:
                    listens[listen.album_id].append(listen)
                    recent[listen.album_id] = listen.listened_at_us, listen.id
        sources = {row.id: row for row in self.session.execute(select(
            IngestionSource.id, IngestionSource.provider, IngestionSource.kind,
        ).where(
            IngestionSource.user_id == self.user_id,
            IngestionSource.provider != "albumary_legacy",
        ))} if any(member.initial_origin_json["kind"] == "ingestion" for _, member in rows) else {}
        library = ListeningLibraryRepository(self.session, self.user_id)
        completed = {str(album.id): library_record(
            album, membership, listens[album.id], entry_source=library.entry_source(membership, sources=sources),
        ) for album, membership in rows}
        latest = [str(album_id) for album_id in sorted(recent, key=recent.get, reverse=True)[:10]]
        return completed, latest

    def _last_checked(self):
        return self.session.scalar(select(UserSpotifyCredentials.last_successful_sync_at).where(
            UserSpotifyCredentials.user_id == self.user_id,
        ))

    def _current_attempts(self, as_of_us):
        """Load present windows only, keeping expired evidence available for rebuilds."""
        rows = self.session.execute(select(AlbumAttempt.id, AlbumAttempt.album_id,
            ListeningAlbum.artist, ListeningAlbum.name,
        ).join(ListeningAlbum, ListeningAlbum.id == AlbumAttempt.album_id).where(
            AlbumAttempt.user_id == self.user_id, AlbumAttempt.published_at_us.is_(None),
            AlbumAttempt.window_end_us >= as_of_us,
        ).order_by(AlbumAttempt.window_start_us.desc(), AlbumAttempt.id.desc()))
        current = {}
        for attempt_id, album_id, artist, name in rows:
            key = str(album_id)
            if key in current:
                continue
            progress = album_attempt_progress(self.session, self.user_id, attempt_id, as_of_us=as_of_us)
            current[key] = {
                "attempt_id": attempt_id, "album_id": album_id, "artist": artist, "album_name": name,
                "total_tracks": progress.eligible_tracks, "matched_tracks": progress.matched_tracks,
                "first_played": iso_time(progress.window_start_us), "window_end": iso_time(progress.window_end_us),
            }
        return current
