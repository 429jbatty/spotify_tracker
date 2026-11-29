"""Read tracking snapshots and append Spotify listens under the SQLite write lock."""

from collections.abc import Collection
from json import JSONDecodeError
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, load_only

from backend.app.album_identity import normalized_artist_title_identity, release_group_identity
from backend.app.database.models import Album, AlbumListen, User, UserSpotifyCredentials
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.repositories.album_catalog import (
    AlbumCatalog, TRACKING_IDENTITY_COLUMNS, credit_source_signature,
)
from backend.app.database.repositories.album_library_entries import ensure_membership, find_membership
from backend.app.database.repositories.album_records import normalize_album_record
from backend.app.database.repositories.spotify_tracking_records import (
    StagedListen, TrackingCatalogAmbiguity, TrackingGuard, TrackingIdentityConflict,
    TrackingMembership, TrackingSnapshot,
)


_MUSICBRAINZ_FILL_FIELDS = (
    "artist_mbid", "release_group_mbid", "release_mbid", "label", "release_year", "release_month", "release_day",
    "image_url", "remote_image_url", "primary_type", "secondary_types", "genres", "tags", "tracklist",
)


class SpotifyTrackingRepository:
    """Use the workflow's transaction for snapshot reads and listen writes."""

    def __init__(self, session: Session):
        self.session = session

    def read_guard(self, user_slug: str) -> TrackingGuard | None:
        query = (
            select(
                User.id, User.profile_uuid, User.slug, User.owner_account_id, User.is_active, User.spotify_sync_enabled,
                UserSpotifyCredentials.user_id.is_not(None), UserSpotifyCredentials.spotify_user_id,
                spotify_tracking_state.generation_value(User.id),
            )
            .outerjoin(UserSpotifyCredentials, UserSpotifyCredentials.user_id == User.id)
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
            guard, token,
            spotify_tracking_state.read_checkpoint_account(self.session, user_id),
            spotify_tracking_state.read_cursor(self.session, user_id),
            spotify_tracking_state.read_partials(self.session, user_id),
            AlbumCatalog(self.session).tracking_memberships(user_id),
            spotify_tracking_state.read_deferred_completions(self.session, user_id),
        )

    def stage_completed_listen(
        self, user_id: int, *, artist: str, title: str, listened_at: str,
        metadata: dict[str, Any] | None, repeat_hint: TrackingMembership | None, can_fill_metadata: bool,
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
            membership_added = credits_changed = False
        else:
            album, catalog_added = self._resolve_or_create(
                catalog, user_id, artist, title, metadata, previous_memberships,
            )
            membership_added = ensure_membership(self.session, user_id, album.id)
            credits_changed = catalog_added
            if membership_added and not catalog_added and can_fill_metadata and metadata:
                credits_changed = self._fill_musicbrainz_metadata(catalog, album, artist, title, metadata)

        statement = insert(AlbumListen).values(
            user_id=user_id, album_id=album.id, listened_at=listened_at, source=album.source,
        ).on_conflict_do_nothing(
            index_elements=[AlbumListen.user_id, AlbumListen.album_id, AlbumListen.listened_at]
        )
        self.session.execute(statement)
        return StagedListen(album.id, membership_added, credits_changed)

    def _fill_musicbrainz_metadata(
        self, catalog: AlbumCatalog, album: Album, artist: str, title: str, metadata: dict[str, Any],
    ) -> bool:
        identity = normalized_artist_title_identity(album.artist, album.name)
        if normalized_artist_title_identity(metadata["artist"], metadata["name"]) != identity:
            return False
        # Require the Spotify spelling to agree before adopting a release group for a title-only row.
        if not release_group_identity(album.release_group_mbid) and (
            normalized_artist_title_identity(artist, title) != identity
        ):
            return False
        for field in ("artist_mbid", "release_group_mbid", "release_mbid"):
            existing_id = release_group_identity(getattr(album, field))
            matched_id = release_group_identity(metadata.get(field))
            if existing_id and matched_id and existing_id != matched_id:
                return False

        try:
            previous_credit_source = credit_source_signature(album)
        except JSONDecodeError:
            # A listen can still use a verified identity when legacy metadata cannot be safely merged.
            return False
        catalog.enrich(album, {field: metadata.get(field) for field in _MUSICBRAINZ_FILL_FIELDS}, only_missing=True)
        # Later completions in the same transaction must see newly filled release-group IDs.
        self.session.flush([album])
        return previous_credit_source != credit_source_signature(album)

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
        surviving_memberships = [self._require_previous_album(user_id, member) for member in previous]
        if len(current) > 1 or len(previous) > 1:
            raise TrackingCatalogAmbiguity
        if surviving_memberships:
            existing = surviving_memberships[0]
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
                raise TrackingCatalogAmbiguity
            key = f"{key} [{release_group[:8]}]"
            if catalog.id_for_key(key) is not None:
                raise TrackingCatalogAmbiguity
        return catalog.stage_create(record, key=key), True
