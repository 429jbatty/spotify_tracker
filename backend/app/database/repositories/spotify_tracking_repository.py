"""Append Spotify listens and stage checkpoint changes under the SQLite write lock."""

from collections.abc import Collection
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, load_only

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.database.models import (
    Album, AlbumInProgress, AlbumListen, User, UserAlbum, UserAppState, UserSpotifyCredentials,
)
from backend.app.database.repositories.album_catalog import AlbumCatalog, TRACKING_IDENTITY_COLUMNS
from backend.app.database.repositories.album_library_entries import ensure_membership, find_membership
from backend.app.database.repositories.album_records import normalize_album_record
from backend.app.database.repositories.spotify_tracking_records import (
    CheckpointAccount, StagedListen, TrackingGuard, TrackingIdentityConflict,
    TrackingMembership, TrackingSnapshot,
)

LAST_CHECKED = "last_checked"
TRACKING_GENERATION = "spotify_tracking_generation"
CHECKPOINT_ACCOUNT = "spotify_tracking_account"


class SpotifyTrackingRepository:
    """Read and stage tracking state in transactions owned by callers."""

    def __init__(self, session: Session):
        self.session = session

    def begin_read(self) -> None:
        """Open a SQLite snapshot before reading the separate tracking tables."""
        self.session.connection().exec_driver_sql("BEGIN")

    def begin_write(self) -> None:
        """Serialize guard checks and writes with other SQLite writers."""
        connection = self.session.connection()
        transaction = self.session.get_transaction()
        if self.session.info.get(TRACKING_GENERATION) is transaction:
            return
        if connection.connection.driver_connection.in_transaction:
            # A caller may already have flushed a write. An UPDATE with no
            # matching rows acquires the write lock if the transaction was deferred.
            connection.exec_driver_sql("UPDATE user_app_state SET value = value WHERE 0")
        else:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        self.session.info[TRACKING_GENERATION] = transaction

    def read_guard(self, user_slug: str) -> TrackingGuard | None:
        query = (
            select(
                User.id, User.profile_uuid, User.slug, User.owner_account_id, User.is_active, User.spotify_sync_enabled,
                UserSpotifyCredentials.user_id.is_not(None), UserSpotifyCredentials.spotify_user_id,
                UserAppState.value,
            )
            .outerjoin(UserSpotifyCredentials, UserSpotifyCredentials.user_id == User.id)
            .outerjoin(UserAppState, (UserAppState.user_id == User.id) & (UserAppState.key == TRACKING_GENERATION))
            .where(User.slug == user_slug.strip().casefold().replace(" ", "-"))
        )
        row = self.session.execute(query).one_or_none()
        return TrackingGuard(*row) if row is not None else None

    def read_snapshot(self, user_slug: str) -> TrackingSnapshot | None:
        guard = self.read_guard(user_slug)
        if guard is None:
            return None
        user_id = guard.user_id
        token = self.session.scalar(
            select(UserSpotifyCredentials.refresh_token).where(UserSpotifyCredentials.user_id == user_id)
        )
        return TrackingSnapshot(
            guard, token, self.read_checkpoint_account(user_id), self.read_cursor(user_id),
            self.read_partials(user_id), AlbumCatalog(self.session).tracking_memberships(user_id),
        )

    def read_checkpoint_account(self, user_id: int) -> CheckpointAccount:
        row = self._app_state_row(user_id, CHECKPOINT_ACCOUNT)
        return CheckpointAccount(row is not None, row[0] if row is not None else None)

    def read_cursor(self, user_id: int) -> str | None:
        row = self._app_state_row(user_id, LAST_CHECKED)
        return row[0] if row is not None else None

    def _app_state_row(self, user_id: int, key: str):
        return self.session.execute(
            select(UserAppState.value).where(UserAppState.user_id == user_id, UserAppState.key == key)
        ).one_or_none()

    def read_partials(self, user_id: int) -> dict[str, Any]:
        albums = self.session.scalars(
            select(AlbumInProgress).where(AlbumInProgress.user_id == user_id)
            .order_by(AlbumInProgress.spotify_album_id)
        )
        partials = {}
        for album in albums:
            record = {
                "album_name": album.album_name,
                "artist": album.artist,
                "total_tracks": album.total_tracks,
                "played_tracks": list(album.played_tracks or []),
                "first_played": album.first_played,
                "last_played": album.last_played,
            }
            if album.completion_logged is not None:
                record["completion_logged"] = album.completion_logged
            partials[album.spotify_album_id] = record
        return partials

    def stage_generation(self, user_id: int) -> None:
        """Invalidate prior snapshots when sync, restore, or credentials change."""
        self._stage_app_state(user_id, TRACKING_GENERATION, uuid4().hex)

    def stage_checkpoint_account(self, user_id: int, spotify_user_id: str | None) -> None:
        self._stage_app_state(user_id, CHECKPOINT_ACCOUNT, spotify_user_id)

    def _stage_app_state(self, user_id: int, key: str, value: str | None) -> None:
        statement = insert(UserAppState).values(user_id=user_id, key=key, value=value)
        self.session.execute(statement.on_conflict_do_update(
            index_elements=[UserAppState.user_id, UserAppState.key],
            set_={"value": statement.excluded.value},
        ))

    def stage_progress(self, user_id: int, *, cursor: str | None, partials: dict[str, Any]) -> None:
        """Replace cursor and partials for one profile without touching completed listens."""
        self._stage_app_state(user_id, LAST_CHECKED, cursor)
        existing = {
            album.spotify_album_id: album
            for album in self.session.scalars(
                select(AlbumInProgress).where(AlbumInProgress.user_id == user_id)
            )
        }
        stale_ids = existing.keys() - partials.keys()
        if stale_ids:
            self.session.execute(delete(AlbumInProgress).where(
                AlbumInProgress.user_id == user_id,
                AlbumInProgress.spotify_album_id.in_(stale_ids),
            ))

        for spotify_album_id, record in partials.items():
            if not isinstance(record, dict):
                continue
            album = existing.get(spotify_album_id)
            if album is None:
                album = AlbumInProgress(user_id=user_id, spotify_album_id=spotify_album_id)
                self.session.add(album)
            album.album_name = record.get("album_name") or "Unknown Album"
            album.artist = record.get("artist") or "Unknown Artist"
            album.total_tracks = record.get("total_tracks") or 0
            album.played_tracks = record.get("played_tracks") or []
            album.first_played = record.get("first_played")
            album.last_played = record.get("last_played")
            album.completion_logged = record.get("completion_logged")

    def stage_completed_listen(
        self, user_id: int, *, artist: str, title: str, listened_at: str,
        metadata: dict[str, Any] | None, repeat_hint: TrackingMembership | None,
        previous_memberships: Collection[TrackingMembership],
    ) -> StagedListen:
        """Resolve against current state and append a listen at most once per timestamp."""
        catalog = AlbumCatalog(self.session)
        if repeat_hint is not None:
            album = self._require_previous_album(user_id, repeat_hint)
            if any(candidate.id != album.id for candidate in catalog.normalized_candidates(
                repeat_hint.normalized_identity, include_legacy=True,
            )):
                raise TrackingIdentityConflict
            catalog_added = membership_added = False
        else:
            album, catalog_added = self._resolve_or_create(
                catalog, user_id, artist, title, metadata, previous_memberships,
            )
            membership_added = ensure_membership(self.session, user_id, album.id)

        statement = insert(AlbumListen).values(
            user_id=user_id, album_id=album.id, listened_at=listened_at, source=album.source,
        ).on_conflict_do_nothing(
            index_elements=[AlbumListen.user_id, AlbumListen.album_id, AlbumListen.listened_at]
        )
        self.session.execute(statement)
        return StagedListen(album.id, catalog_added, membership_added)

    def _require_previous_album(self, user_id: int, hint: TrackingMembership) -> Album:
        # A repeat cannot re-create a membership removed or merged during the fetch.
        album = self.session.get(Album, hint.album_id, options=[load_only(*TRACKING_IDENTITY_COLUMNS)])
        if album is None or find_membership(self.session, user_id, hint.album_id) is None:
            raise TrackingIdentityConflict
        current_group = release_group_identity(album.release_group_mbid)
        if hint.release_group is not None:
            if current_group != hint.release_group:
                raise TrackingIdentityConflict
        elif normalized_artist_title_identity(album.artist, album.name) != hint.normalized_identity:
            raise TrackingIdentityConflict
        return album

    def _resolve_or_create(
        self, catalog: AlbumCatalog, user_id: int, artist: str, title: str,
        metadata: dict[str, Any] | None, previous_memberships: Collection[TrackingMembership],
    ) -> tuple[Album, bool]:
        key, record = normalize_album_record({
            **(metadata or {}),
            "artist": (metadata or {}).get("artist") or artist,
            "name": (metadata or {}).get("name") or title,
            "entry_source": "spotify_sync",
        })
        release_group = release_group_identity(record.get("release_group_mbid"))
        identity = normalized_artist_title_identity(record["artist"], record["name"])
        exact = catalog.release_group_candidates(release_group, identity_only=True) if release_group else []
        current = exact or [
            candidate for candidate in catalog.normalized_candidates(identity, include_legacy=True)
            if release_group is None
            or release_group_identity(candidate.release_group_mbid) in (None, release_group)
        ]
        # Metadata can resolve a Spotify edition title to a membership that
        # the original display key did not find. Recheck that membership too.
        previous = [member for member in previous_memberships if release_group and member.release_group == release_group]
        previous = previous or [
            member for member in previous_memberships
            if member.normalized_identity == identity
            and (release_group is None or member.release_group in (None, release_group))
        ]
        if len(current) > 1 or len(previous) > 1:
            raise TrackingIdentityConflict
        if previous:
            existing = self._require_previous_album(user_id, previous[0])
            if current and current[0].id != existing.id:
                # A surviving ungrouped membership can share a title with
                # the release group identified by MusicBrainz.
                if exact and previous[0].release_group is None:
                    return current[0], False
                raise TrackingIdentityConflict
            return existing, False
        if current:
            return current[0], False

        if catalog.id_for_key(key) is not None:
            if release_group is None:
                raise TrackingIdentityConflict
            key = f"{key} [{release_group[:8]}]"
            if catalog.id_for_key(key) is not None:
                raise TrackingIdentityConflict
        return catalog.stage_create(record, key=key), True

    def stage_sync_success(self, user_id: int, *, synced_at: str) -> None:
        credentials = self.session.get(UserSpotifyCredentials, user_id)
        credentials.last_successful_sync_at = synced_at
        credentials.last_sync_error = None

    def stage_sync_error(self, user_id: int, *, message: str) -> None:
        credentials = self.session.get(UserSpotifyCredentials, user_id)
        credentials.last_sync_error = message
