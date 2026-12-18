"""Detached storage evidence for the due-event resolver and its write fence."""

from dataclasses import dataclass

from backend.app.observability import cache_lookup
import re

from backend.app.clients.listenbrainz import RecordingQuery
from backend.app.database.repositories.release_tracklist_cache import get_tracklist
from backend.app.database.repositories.album_attempt_repository import AlbumAttemptRepository
from backend.app.database.repositories.listening_catalog_repository import CacheCandidate, ListeningCatalogRepository
from backend.app.database.repositories.recording_mapping_repository import RecordingMappingRepository, RecordingState
from backend.app.database.transactions import begin_read
from backend.app.services.metadata.listening_lookup import AlbumContext, IdentityConflict, LOCAL_TITLE_LIMIT
from backend.app.services.metadata.reference import Reference, SongEvidence, WorkingReference, positive_number, public_mbid

from .plays import stable_key, utc_us


@dataclass(frozen=True)
class EventInput:
    """One immutable submitted identity and the mutable inputs it was resolved against."""

    event_id: int
    user_id: int
    authority: tuple
    submitted_id: str
    listened_at_us: int
    source_id: int
    original: dict
    title: str
    artist: str
    release_name: str | None
    track_number: str | None
    duration_ms: int | None
    album_id: int | None
    status: str
    explanation: dict | None
    next_check_us: int | None
    excluded: bool
    mapping: RecordingState

    @classmethod
    def capture(cls, repository, event):
        """Capture event, current profile identity and mapping inputs in one snapshot.

        Args:
            repository: Event repository reading submitted fields and profile identity.
            event: Detached play evidence, profile identity and current mapping state.
        """
        inputs = repository.resolution_inputs(event)
        if not inputs:
            return None
        submitted, profile = inputs
        mapping = RecordingMappingRepository(repository.session).state(event.user_id, event.submitted_id)
        return cls(
            event.id, event.user_id, (profile.profile_uuid, profile.owner_account_id),
            event.submitted_id, event.listened_at_us, event.ingestion_source_id, event.original_report_json,
            submitted.title, submitted.artist, submitted.release_name, submitted.track_number, submitted.duration_ms,
            event.album_id, event.resolution_status, event.resolution_json, event.next_check_us,
            bool(event.excluded_from_completion), mapping,
        )

    def matches(self, current):
        """Fence off-lock work against changed evidence, mapping and profile ownership."""
        return (self == current and stable_key(self.original) == stable_key(current.original)
                and stable_key(self.explanation) == stable_key(current.explanation))

    @property
    def query(self):
        """Project only submitted music fields for the recording service."""
        return RecordingQuery(self.artist, self.title, self.release_name)


def _object(value):
    return value if isinstance(value, dict) else {}


def _claim_values(namespaces, field):
    return {mbid for namespace in namespaces if (mbid := public_mbid(namespace.get(field)))}


def _claims(namespaces, field):
    values = _claim_values(namespaces, field)
    if len(values) > 1:
        raise IdentityConflict(f"conflicting_{field}_claims")
    return next(iter(values), None)


def reported_context(event):
    """Project only supported source evidence and qualified MusicBrainz claims.

    Args:
        event: Detached retained event whose original envelope is immutable.

    Returns:
        AlbumContext, song evidence and supplied MusicBrainz recording claim.
    """
    ids = _object(event.original.get("supplied_ids"))
    metadata = _object(event.original.get("source_metadata"))
    namespaces = [_object(ids.get(provider)) for provider in ("musicbrainz", "lastfm")]
    migration = _object(event.original.get("migration"))
    if migration.get("source_format") == "lastfm":
        # Use explicitly native IDs from retained Last.fm data, never the
        # historical matcher enrichment stored beside that payload.
        native = _object(event.original.get("source_payload"))
        album = _object(native.get("album"))
        namespaces.append({"release_mbid": album.get("mbid"), "recording_mbid": native.get("mbid")})
    supplied = _claims(namespaces, "recording_mbid")
    group = _claims(namespaces, "release_group_mbid")
    # Multiple releases can agree on the same group; verify their memberships.
    releases = tuple(sorted(_claim_values(namespaces, "release_mbid")))
    lastfm_release = None
    lastfm = _object(ids.get("lastfm"))
    if (not event.mapping.own and metadata.get("format") == "recenttracks" and supplied
            and supplied == public_mbid(lastfm.get("recording_mbid"))):
        lastfm_release = public_mbid(lastfm.get("release_mbid"))
    spotify = _object(ids.get("spotify")).get("album_id")
    # This identifier is used only as a Spotify album URL path segment.
    spotify = spotify if isinstance(spotify, str) and re.fullmatch(r"[A-Za-z0-9]{1,64}", spotify) else None
    artist = metadata.get("release_artist")
    artist = artist if isinstance(artist, str) and artist.strip() else None
    disc = positive_number(metadata.get("disc_number"))
    track = positive_number(event.track_number)
    return (
        AlbumContext(event.release_name, artist or event.artist, bool(artist), group, releases, spotify,
                     lastfm_release_mbid=lastfm_release),
        SongEvidence(event.title, event.artist, event.duration_ms, (disc, track) if disc and track else None, supplied),
        supplied,
    )


@dataclass(frozen=True)
class CatalogAlbum:
    """Public catalog fields that can affect album identity or reference selection."""

    group: dict
    reference: Reference | None
    album_id: int
    updated_at_us: int | None
    remote_image_url: str | None

    @classmethod
    def capture(cls, row):
        """Return detached public album evidence or None for a missing/private row.

        Args:
            row: Provider or persisted record being projected.
        """
        if row is None or not row.release_group_mbid or row.owner_user_id is not None:
            return None
        metadata = row.metadata_json
        return cls({
            "id": row.release_group_mbid, "title": row.name, "artist-credit-phrase": row.artist,
            "artist-credit": [{"name": name, "artist": {"id": row.artist_mbid if index == 0 else None}}
                              for index, name in enumerate(metadata.get("artist_credit_names") or [row.artist])],
            "primary-type": metadata.get("primary_type"), "secondary-type-list": metadata.get("secondary_types") or [],
            "alias-list": [{"alias": alias} for alias in metadata.get("aliases") or [] if isinstance(alias, str)],
        }, Reference.saved(row.release_mbid, row.tracklist_json), row.id, row.metadata_updated_at_us, row.remote_image_url)


@dataclass(frozen=True)
class CachedLookup:
    """Raw stored cache envelope; typed fields are checked before use."""

    status: str
    album_id: int | None
    release_mbid: str | None
    result: dict
    updated_at_us: int
    next_check_us: int | None

    @classmethod
    def capture(cls, row):
        if row is None:
            return None
        return cls(row.status, row.album_id, row.release_mbid, row.result_json, row.updated_at_us, row.next_check_us)

    def current(self, now_us):
        """Only scheduled cache misses and candidate queries expire."""
        return self.next_check_us is None or self.next_check_us > now_us

    def candidates(self):
        """Parse only the allowlisted candidate shape used by current writes."""
        if self.status != "candidates" or set(self.result) != {"candidates"}:
            return ()
        rows = self.result["candidates"]
        if not isinstance(rows, list) or len(rows) > 25:
            return ()
        entries = []
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"group_mbid", "release_mbid"}
                    or not public_mbid(row["group_mbid"])
                    or (row["release_mbid"] is not None and not public_mbid(row["release_mbid"]))):
                return ()
            entries.append(CacheCandidate(row["group_mbid"], row["release_mbid"]))
        return tuple(entries)


class CatalogFacts:
    """Read short committed snapshots and remember each plan's catalog dependencies."""

    def __init__(self, session, now_us=None):
        self.session = session
        self.now_us = now_us
        self.memo = {}
        self.used = set()

    def __call__(self, operation, *args):
        """Read a memoized fact after ending any previous storage unit of work.

        Args:
            operation: Named catalog fact to read (group, release, title, cache, working, or album).
            args: Fact keys forming the rest of the request memo key.
        """
        key = operation, *args
        cache_lookup("catalog_fact_memo", "memo_hit" if key in self.memo else "miss")
        if key not in self.memo:
            with self.session.begin():
                begin_read(self.session)
                self.memo[key] = self.read(self.session, key)
            if operation == "cache":
                cached = self.memo[key]
                moment = self.now_us if self.now_us is not None else utc_us()
                outcome = "miss" if cached is None else "expired" if not cached.current(moment) else {
                    "no_match": "stored_negative", "verified": "stored_verified", "candidates": "stored_candidates",
                }.get(cached.status, "stored_other")
                cache_lookup(f"durable_{args[0]}", outcome)
        self.used.add(key)
        return self.memo[key]

    def dependencies(self):
        """Capture and clear the current event's fact dependencies."""
        result = tuple((key, self.memo[key]) for key in self.used)
        self.used.clear()
        return result

    @staticmethod
    def read(session, key):
        """Read the same fact during planning or beneath the listening write fence.

        Args:
            session: Caller-owned SQLAlchemy session for the stated read or write unit.
            key: Named catalog fact and its lookup arguments.
        """
        operation, *args = key
        catalog = ListeningCatalogRepository(session)
        if operation == "group":
            return CatalogAlbum.capture(catalog.shared_group(*args))
        if operation == "release":
            return tuple(CatalogAlbum.capture(row) for row in catalog.shared_release(*args))
        if operation == "source_tracklist":
            row = get_tracklist(session, *args)
            if not row:
                return None
            group, tracks, fetched = row
            reference = Reference.saved(args[0], tracks)
            return (group, reference, fetched) if public_mbid(group) and reference else None
        if operation == "title":
            return tuple(CatalogAlbum.capture(row) for row in catalog.shared_title(*args, limit=LOCAL_TITLE_LIMIT))
        if operation == "cache":
            return CachedLookup.capture(catalog.cached(*args))
        if operation == "working":
            user_id, listened_at_us, group_mbid = args
            rows = AlbumAttemptRepository(session, user_id).working_references(group_mbid, listened_at_us)
            return tuple(WorkingReference(row.id, row.window_start_us, row.window_end_us,
                                          Reference(row.release_mbid, row.tracklist_json)) for row in rows)
        if operation == "album":
            try:
                return CatalogAlbum.capture(catalog.get(*args, user_id=None))
            except KeyError:
                return None
        raise ValueError("Unknown catalog fact")
