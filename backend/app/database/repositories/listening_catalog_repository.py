"""Target shared catalog and profile-private unresolved album boundaries."""

from sqlalchemy import or_, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.database.listening_validation import integer, nonblank, object_json, track_positions, uuid_text
from backend.app.database.models.listening import AlbumLookupCache, ListeningAlbum
from .listening.transaction import require_write


class ListeningCatalogRepository:
    """Keep verified shared catalog data separate from profile-private unresolved rows."""

    def __init__(self, session):
        """Bind catalog operations to a caller-owned session.

        Args:
            session: SQLAlchemy session for reads and listening_write mutations.
        """
        self.session = session

    def get(self, album_id, *, user_id):
        """Load a shared album or a private album owned by the profile.

        Args:
            album_id: Stable album identifier.
            user_id: Profile requesting access.

        Returns:
            The accessible album.

        Raises:
            KeyError: The album is missing or private to another profile.
        """
        row = self.session.scalar(select(ListeningAlbum).where(ListeningAlbum.id == album_id,
            or_(ListeningAlbum.owner_user_id.is_(None), ListeningAlbum.owner_user_id == user_id)))
        if row is None:
            raise KeyError("Album not found for profile")
        return row

    def create(self, *, artist, name, album_key, user_id=None, release_group_mbid=None, metadata=None):
        """Create either a shared identified album or an owned unresolved album.

        Args:
            artist: Display artist name.
            name: Display album name.
            album_key: Canonical artist/title lookup key, distinct from stable album identity.
            user_id: Private owner; must be None for a shared identified group.
            release_group_mbid: Canonical group UUID; must be None for a private album.
            metadata: Initial catalog metadata object, or None for an empty object.

        Returns:
            The flushed album row.

        Raises:
            ValueError: Names, ownership/group choice, UUID, or metadata are invalid.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        nonblank(artist); nonblank(name); nonblank(album_key)
        if (user_id is None) == (release_group_mbid is None):
            raise ValueError("Choose shared group or private owner")
        if release_group_mbid is not None:
            uuid_text(release_group_mbid)
        row = ListeningAlbum(artist=artist, name=name, album_key=album_key, owner_user_id=user_id,
            release_group_mbid=release_group_mbid, source="musicbrainz" if release_group_mbid else "manual",
            entry_source="manual", metadata_json=object_json(metadata or {}))
        self.session.add(row); self.session.flush()
        return row

    def set_reference(self, album_id, *, user_id, release_mbid, tracklist, now_us):
        """Replace the catalog default release and completion tracklist.

        The caller must verify release-group membership before using this persistence
        method; this layer validates local shape and performs no provider lookup.

        Args:
            album_id: Shared album whose default reference is being updated.
            user_id: Profile used to authorize album access.
            release_mbid: Verified MusicBrainz release UUID within the album group.
            tracklist: Validated media/track JSON for the selected release.
            now_us: Metadata update time in UTC epoch microseconds.

        Returns:
            The updated album; existing attempts retain their own pinned references.

        Raises:
            ValueError: The album is unresolved or reference data is invalid.
            KeyError: The album is missing or inaccessible.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        row = self.get(album_id, user_id=user_id)
        if row.release_group_mbid is None:
            raise ValueError("Reference requires an identified shared group")
        uuid_text(release_mbid); track_positions(tracklist); integer(now_us)
        row.release_mbid, row.tracklist_json, row.metadata_updated_at_us = release_mbid, tracklist, now_us
        self.session.flush()
        return row

    def cache(self, *, kind, query_key, status, result, now_us, album_id=None, release_mbid=None, next_check_us=None):
        """Upsert one typed, shared metadata lookup result.

        Requires listening_write. Existing ORM instances are expired after the SQL upsert
        so subsequent reads in the same session see the new cache contents.

        Args:
            kind: Cache namespace accepted by the schema.
            query_key: Nonempty binary key including the lookup/version namespace.
            status: Result state accepted for this cache kind.
            result: Shared JSON result without private reports, overrides, or credentials.
            now_us: Cache update time in UTC epoch microseconds.
            album_id: Optional shared album association; private albums are rejected by SQLite.
            release_mbid: Optional verified release UUID.
            next_check_us: Optional UTC epoch microseconds for retry eligibility.

        Raises:
            ValueError: Cache fields are malformed or contain recognized private keys.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        object_json(result); integer(now_us)
        if any(key in result for key in ("user_id", "private_override", "source_payload", "refresh_token", "access_token")):
            raise ValueError("Private payload cannot enter shared catalog cache")
        if not isinstance(query_key, bytes) or not query_key:
            raise ValueError("Expected binary namespaced cache key")
        if release_mbid is not None:
            uuid_text(release_mbid)
        if next_check_us is not None:
            integer(next_check_us)
        prior = self.session.get(AlbumLookupCache, (kind, query_key))
        statement = insert(AlbumLookupCache).values(kind=kind, query_key=query_key, status=status,
            result_json=result, updated_at_us=now_us, next_check_us=next_check_us,
            album_id=album_id, release_mbid=release_mbid)
        self.session.execute(statement.on_conflict_do_update(index_elements=["kind", "query_key"],
            set_={key: getattr(statement.excluded, key) for key in
                  ("status", "result_json", "updated_at_us", "next_check_us", "album_id", "release_mbid")}))
        if prior:
            self.session.expire(prior)
        self.session.flush()

    def cached(self, kind, query_key):
        """Read a typed cache entry without performing a provider request.

        Args:
            kind: Cache namespace.
            query_key: Binary namespaced lookup key.

        Returns:
            The cache row, or None if absent; callers decide freshness/retry policy.
        """
        return self.session.get(AlbumLookupCache, (kind, query_key))
