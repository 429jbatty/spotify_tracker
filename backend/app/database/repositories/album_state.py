"""Read and replace one profile's complete tracking snapshot."""

from collections import Counter
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backend.app.database.models import Album, AlbumListen, User, UserAlbum, UserSpotifyCredentials
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_catalog import credit_source_signature
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_library_entries import (
    delete_memberships_and_listens,
    ensure_membership,
    stage_listen,
    stage_listen_if_new,
)
from backend.app.database.repositories.album_records import normalize_completed_albums
from backend.app.database.repositories.credit_repository import CreditRepository
from backend.app.database.transactions import begin_write


class AlbumStateRepository:
    def __init__(self, session: Session, user: User):
        self.session = session
        self.user = user
        self._library = AlbumLibrary(session, user)

    def load(self) -> dict[str, Any]:
        return {
            "last_checked": spotify_tracking_state.read_cursor(self.session, self.user.id),
            "albums_in_progress": spotify_tracking_state.read_partials(self.session, self.user.id),
            "completed_albums": self._library.list_records(),
            "most_recently_listened": self._most_recently_listened(),
        }

    def replace(self, state: dict[str, Any]) -> None:
        """Restore a full profile snapshot and invalidate any in-flight live sync."""
        begin_write(self.session)
        user_id = self.user.id
        album_ids = self._sync_completed_albums(state.get("completed_albums", {}))
        # Old snapshots can include completed partials. Drop them before
        # staging so any persisted row with that key is removed too.
        partials = {
            album_id: {key: value for key, value in record.items() if key != "completion_logged"}
            for album_id, record in state.get("albums_in_progress", {}).items()
            if isinstance(record, dict) and not record.get("completion_logged")
        }
        spotify_tracking_state.stage_progress(
            self.session, user_id, cursor=state.get("last_checked"), partials=partials,
        )
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        # Snapshots carry no Spotify account ID. A connected restore attributes
        # its progress to the current connection.
        if credentials is not None:
            spotify_tracking_state.stage_checkpoint_account(self.session, user_id, credentials.spotify_user_id)
        spotify_tracking_state.stage_generation(self.session, user_id)
        CreditRepository(self.session).stage_changed_album_credits(album_ids)
        self.session.commit()

    def _sync_completed_albums(self, completed_albums: dict[str, Any]) -> list[int]:
        """Reconcile memberships and listens with the normalized restore set."""
        catalog = self._library.catalog
        normalized = normalize_completed_albums(completed_albums)
        key_counts = Counter(key for key, _record in normalized)
        resolved = [
            (key, record, catalog.resolve_identity(record, match_ungrouped=key_counts[key] == 1))
            for key, record in normalized
        ]
        incoming_ids = {album.id for _, _, album in resolved if album is not None}
        existing_ids = set(self.session.scalars(
            select(Album.id).join(UserAlbum).where(UserAlbum.user_id == self.user.id)
        ))
        stale_ids = list(existing_ids - incoming_ids)
        if stale_ids:
            delete_memberships_and_listens(self.session, self.user.id, stale_ids)
            catalog.delete_albums_without_memberships(stale_ids)
            self.session.flush()

        changed_credit_ids: list[int] = []
        synced_ids: set[int] = set()
        for key, record, album in resolved:
            album = album or catalog.resolve_identity(record, match_ungrouped=key_counts[key] == 1)
            previous_credit_source = credit_source_signature(album) if album is not None else None
            album = catalog.enrich_or_create(record, album, key=key)
            self.session.flush()
            if previous_credit_source != credit_source_signature(album):
                changed_credit_ids.append(album.id)

            ensure_membership(self.session, self.user.id, album.id)
            if album.id in synced_ids:
                for timestamp in record["listen_history"]:
                    stage_listen_if_new(self.session, self.user.id, album, timestamp)
            else:
                self._sync_listens(album, record["listen_history"])
                synced_ids.add(album.id)
        return changed_credit_ids

    def _sync_listens(self, album: Album, listen_history: list[str]) -> None:
        existing = set(self._library.listen_timestamps(album.id))
        stale = existing - set(listen_history)
        if stale:
            self.session.execute(delete(AlbumListen).where(
                AlbumListen.user_id == self.user.id,
                AlbumListen.album_id == album.id,
                AlbumListen.listened_at.in_(stale),
            ))
        for timestamp in listen_history:
            if timestamp not in existing:
                stage_listen(self.session, self.user.id, album, timestamp)
                existing.add(timestamp)

    def _most_recently_listened(self, limit: int = 10) -> list[str]:
        rows = self.session.execute(
            select(Album.album_key)
            .join(AlbumListen)
            .where(AlbumListen.user_id == self.user.id)
            .group_by(Album.id)
            .order_by(func.max(AlbumListen.listened_at).desc())
            .limit(limit)
        )
        return [row[0] for row in rows]
