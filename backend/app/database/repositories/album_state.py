"""Read and replace one profile's complete tracking snapshot."""

from collections import Counter
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backend.app.database.models import Album, AlbumListen, User, UserAlbum, UserSpotifyCredentials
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

from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository


class AlbumStateRepository:
    def __init__(self, session: Session, user: User):
        self.session = session
        self.user = user
        self._library = AlbumLibrary(session, user)

    def load(self) -> dict[str, Any]:
        tracking = SpotifyTrackingRepository(self.session)
        return {
            "last_checked": tracking.read_cursor(self.user.id),
            "albums_in_progress": tracking.read_partials(self.user.id),
            "completed_albums": self._library.list_records(),
            "most_recently_listened": self._most_recently_listened(),
        }

    def replace(self, state: dict[str, Any]) -> None:
        """Restore a full profile snapshot and invalidate any in-flight live sync."""
        tracking = SpotifyTrackingRepository(self.session)
        tracking.begin_write()
        user_id = self.user.id
        album_ids = self._sync_completed_albums(state.get("completed_albums", {}))
        tracking.stage_progress(
            user_id, cursor=state.get("last_checked"), partials=state.get("albums_in_progress", {}),
        )
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        # Snapshots carry no Spotify account ID. A connected restore attributes
        # its progress to the current connection.
        if credentials is not None:
            tracking.stage_checkpoint_account(user_id, credentials.spotify_user_id)
        tracking.stage_generation(user_id)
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
