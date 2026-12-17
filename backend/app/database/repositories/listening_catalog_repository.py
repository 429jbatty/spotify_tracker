"""Target shared catalog and profile-private unresolved album boundaries."""

from dataclasses import dataclass

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.sqlite import insert

from backend.app.album_identity import normalized_artist_title_identity
from backend.app.database.listening_validation import integer, nonblank, object_json, track_positions, uuid_text
from backend.app.database.models.listening import AlbumLookupCache, ListeningAlbum
from .album_records import album_display_key
from .credit_repository import CreditRepository
from .listening.transaction import require_write


@dataclass(frozen=True)
class CacheCandidate:
    """Public MusicBrainz candidate identity; no source or user data is accepted.

    Args:
        group_mbid: Canonical release-group UUID.
        release_mbid: Optional canonical release UUID.
    """
    group_mbid: str
    release_mbid: str | None = None

    def projection(self):
        """Validate and return the approved shared JSON fields."""
        uuid_text(self.group_mbid)
        if self.release_mbid is not None:
            uuid_text(self.release_mbid)
        return {"group_mbid": self.group_mbid, "release_mbid": self.release_mbid}


@dataclass(frozen=True)
class CacheResult:
    """Public cache result containing only typed candidate identities.

    Args:
        candidates: Immutable tuple of typed public candidates; empty for other states.
    """
    candidates: tuple[CacheCandidate, ...] = ()

    def projection(self):
        """Validate candidate types and return an allowlisted JSON object."""
        if type(self.candidates) is not tuple or any(type(c) is not CacheCandidate for c in self.candidates):
            raise ValueError("Expected a tuple of public cache candidates")
        return {"candidates": [c.projection() for c in self.candidates]} if self.candidates else {}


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
            release_group_mbid=release_group_mbid, normalized_identity=normalized_artist_title_identity(artist, name), metadata_json=object_json(metadata or {}))
        self.session.add(row); self.session.flush()
        return row

    def private_album(self, user_id, artist, name, *, except_id=None):
        """Find an unambiguous unresolved album in the requesting profile."""
        identity = normalized_artist_title_identity(artist, name)
        rows = self.session.scalars(select(ListeningAlbum).where(
            ListeningAlbum.owner_user_id == user_id,
            or_(ListeningAlbum.normalized_identity == identity, ListeningAlbum.normalized_identity.is_(None)),
        ))
        matches = [row for row in rows if row.id != except_id and
                   normalized_artist_title_identity(row.artist, row.name) == identity]
        if len(matches) > 1:
            raise ValueError("Multiple private albums match. Select an existing album by ID.")
        return matches[0] if matches else None

    def create_private(self, user_id, artist, name, fields, *, now_us):
        """Store an unresolved owner-entered album using only descriptive fields."""
        album = self.create(artist=artist, name=name, album_key=album_display_key(artist, name), user_id=user_id)
        return self.edit_description(album, fields, now_us=now_us)

    def edit_description(self, album, fields, *, now_us):
        """Apply edits without changing album identity or replacing another album.

        Args:
            album: Album whose visibility and caller membership were established.
            fields: Accepted descriptive fields from the library action.
            now_us: Time of the committed metadata change.
        """
        require_write(self.session)
        artist = (fields.get("artist", album.artist) or "").strip()
        name = (fields.get("name", album.name) or "").strip()
        nonblank(artist)
        nonblank(name)
        old_identity = normalized_artist_title_identity(album.artist, album.name)
        identity = normalized_artist_title_identity(artist, name)
        if identity != old_identity and album.owner_user_id is not None:
            if self.private_album(album.owner_user_id, artist, name, except_id=album.id):
                raise ValueError("An album with the requested identity already exists in this profile.")
        album.artist, album.name = artist, name
        album.album_key, album.normalized_identity = album_display_key(artist, name), identity
        for field in ("release_year", "release_month", "release_day", "label", "image_url", "remote_image_url"):
            if field in fields:
                setattr(album, field, fields[field])
        metadata = {**album.metadata_json}
        for field in ("spotify_url", "musicbrainz_url"):
            if field in fields:
                if fields[field]:
                    metadata[field] = fields[field]
                else:
                    metadata.pop(field, None)
        if "image_url" in fields and fields["image_url"] != album.remote_image_url:
            # An explicitly replaced remote cover must not keep the prior cached cover.
            album.remote_image_url = fields["image_url"]
            album.local_image_path = None
        album.metadata_json = metadata
        album.metadata_updated_at_us = integer(now_us)
        self.session.flush()
        if identity != old_identity:
            CreditRepository(self.session).stage_changed_album_credits([album.id])
        return album

    def identify_private(self, album, *, user_id, group_mbid):
        """Identify the same private row while rejecting existing group ownership."""
        require_write(self.session)
        uuid_text(group_mbid)
        if album.owner_user_id != user_id or album.release_group_mbid is not None:
            raise ValueError("Only this profile's unresolved album can be identified.")
        existing = self.shared_group(group_mbid)
        if existing is not None:
            raise ValueError("The MusicBrainz group already belongs to another album.")
        album.owner_user_id, album.release_group_mbid = None, group_mbid
        self.session.flush()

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
        CreditRepository(self.session).stage_changed_album_credits([row.id])
        return row

    def cache(self, *, kind, query_key, status, result, now_us, album_id=None, release_mbid=None, next_check_us=None):
        """Upsert one typed, shared metadata lookup result.

        Requires listening_write. Existing ORM instances are expired after the SQL upsert
        so subsequent reads in the same session see the new cache contents.

        Args:
            kind: Cache namespace accepted by the schema.
            query_key: Nonempty binary key including the lookup/version namespace.
            status: Result state accepted for this cache kind.
            result: CacheResult containing only approved public candidate identities.
            now_us: Cache update time in UTC epoch microseconds.
            album_id: Optional shared album association; private albums are rejected by SQLite.
            release_mbid: Optional verified release UUID.
            next_check_us: Optional UTC epoch microseconds for retry eligibility.

        Raises:
            ValueError: Cache fields or the typed result are malformed.
            RuntimeError: No listening_write transaction is active.
        """
        require_write(self.session)
        integer(now_us)
        if type(result) is not CacheResult:
            raise ValueError("Expected a typed public cache result")
        result_json = result.projection()
        if kind not in ("provider_album", "text_search") or not (
            (status == "verified" and kind == "provider_album" and album_id is not None and not result.candidates)
            or (status == "candidates" and kind == "text_search" and album_id is None and bool(result.candidates))
            or (status == "no_match" and album_id is None and release_mbid is None and not result.candidates)
        ):
            raise ValueError("Invalid cache kind, status, or result")
        if not isinstance(query_key, bytes) or not query_key:
            raise ValueError("Expected binary namespaced cache key")
        if release_mbid is not None:
            uuid_text(release_mbid)
        if next_check_us is not None:
            integer(next_check_us)
        prior = self.session.get(AlbumLookupCache, (kind, query_key))
        statement = insert(AlbumLookupCache).values(kind=kind, query_key=query_key, status=status,
            result_json=result_json, updated_at_us=now_us, next_check_us=next_check_us,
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
            Migrated legacy JSON has a different shape and must be verified by the resolver.
        """
        return self.session.get(AlbumLookupCache, (kind, query_key))

    def shared_group(self, group_mbid):
        """Find the single shared album for a verified release group.

        Args:
            group_mbid: Canonical public MusicBrainz release-group identifier.
        """
        return self.session.scalar(select(ListeningAlbum).where(ListeningAlbum.release_group_mbid == group_mbid))

    def shared_release(self, release_mbid):
        """Read exact public release matches with enough rows to detect ambiguity."""
        return tuple(self.session.scalars(select(ListeningAlbum).where(
            ListeningAlbum.release_mbid == release_mbid, ListeningAlbum.owner_user_id.is_(None),
        ).order_by(ListeningAlbum.id).limit(2)))

    def shared_title(self, title, *, limit):
        """Find shared title candidates only, keeping private rows out of identification.

        Args:
            title: Submitted album title used for bounded public candidate selection.
            limit: Maximum number of results accepted for this bounded request.
        """
        return list(self.session.scalars(select(ListeningAlbum).where(
            ListeningAlbum.owner_user_id.is_(None), func.lower(ListeningAlbum.name) == title.lower(),
        ).order_by(ListeningAlbum.id).limit(limit)))

    def update_description(self, row, *, description, image_url=None, now_us, canonical_names=False):
        """Apply usable descriptive fields to one verified album.

        Args:
            row: Shared album already checked by the caller against the fetched group.
            description: Public descriptive album fields projected from MusicBrainz.
            image_url: Optional canonical remote front cover.
            now_us: Update timestamp in UTC epoch microseconds.
            canonical_names: Allow an explicit refresh to update names within the same group.
        """
        require_write(self.session)
        if row.release_group_mbid != description["release_group_mbid"]:
            raise ValueError("Description belongs to a different release group")
        if canonical_names:
            row.artist, row.name = description["artist"], description["name"]
            row.album_key = album_display_key(row.artist, row.name)
            row.normalized_identity = normalized_artist_title_identity(row.artist, row.name)
        for field in ("artist_mbid", "release_year", "release_month", "release_day", "label"):
            if description.get(field) is not None:
                setattr(row, field, description[field])
        info = dict(row.metadata_json)
        for field in ("primary_type", "secondary_types", "genres", "tags", "aliases", "artist_credit_names"):
            if description.get(field):
                info[field] = description[field]
        row.metadata_json = info
        if image_url:
            row.image_url = image_url
            row.remote_image_url = image_url
        row.metadata_updated_at_us = integer(now_us)
        self.session.flush()
