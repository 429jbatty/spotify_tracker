"""Refresh a profile's identified album without modifying attempt snapshots."""

from dataclasses import dataclass
import re
from urllib.parse import urlsplit

import structlog
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile, ProfileAuthorityChanged
from backend.app.clients import musicbrainz as mb
from backend.app.database.engine import SessionFactory
from backend.app.database.models import User
from backend.app.database.repositories.album_operation_targets import AlbumTarget
from backend.app.database.repositories.album_records import library_record
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.listening_catalog_repository import ListeningCatalogRepository
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.persistence_logging import database_error_fields
from backend.app.services.auth.entrypoints import require_current_profile
from backend.app.services.listening.plays import iso_time, utc_us
from backend.app.services.listening.resolution_inputs import CatalogAlbum, CatalogFacts

from .listening_lookup import AlbumContext, BatchBudget, IdentityConflict, ListeningAlbumLookup, LookupDeferred
from .records import listening_album_description, listening_cover_url

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class OperatorProfile:
    """Permanent operator-selected profile identity, independent of web ownership."""

    id: int
    uuid: str
    slug: str


@dataclass(frozen=True, slots=True)
class RefreshSelection:
    """Stable album target and display context captured before remote lookup."""

    target: AlbumTarget
    artist: str
    title: str

    @classmethod
    def from_album(cls, album) -> "RefreshSelection":
        return cls(AlbumTarget.from_album(album), album.artist, album.name)


@dataclass(frozen=True, slots=True)
class RefreshedAlbum:
    """Committed profile album response and nonfatal metadata warnings."""

    record: dict
    warnings: list[str]


class NoMetadataError(LookupError):
    """The selected album has no refreshable MusicBrainz identity."""


class RefreshUnavailable(LookupError):
    """A provider failure left the current album unchanged."""


class AlbumChanged(ValueError):
    """The selected membership or album changed before the refresh commit."""

    def __init__(self) -> None:
        super().__init__("The album changed during metadata lookup. Please try again.")


def require_operator_profile(session: Session, profile: OperatorProfile) -> User:
    user = UserRepository(session).find_by_slug(profile.slug)
    if user is None or (user.id, user.profile_uuid) != (profile.id, profile.uuid):
        raise ProfileAuthorityChanged()
    return user


def _profile(session, profile):
    if isinstance(profile, AuthorizedProfile):
        return require_current_profile(session, profile)
    return require_operator_profile(session, profile)


def _spotify_id(url):
    if not url:
        return None
    parts = urlsplit(url)
    path = re.fullmatch(r"/album/([A-Za-z0-9]{1,64})/?", parts.path)
    if parts.scheme != "https" or parts.netloc != "open.spotify.com" or not path:
        raise ValueError("Enter a Spotify album URL.")
    return path[1]


def _replacement(session, current, spotify_album, now_us):
    """Fetch a fresh standard release after verifying any supplied Spotify URL.

    Args:
        session: Caller-owned SQLAlchemy session for the stated read or write unit.
        current: Detached public album snapshot selected before provider work.
        spotify_album: Optional Spotify album ID requiring same-group MusicBrainz verification.
        now_us: Fixed operation time in UTC epoch microseconds.
    """
    budget = BatchBudget()
    facts = CatalogFacts(session)
    lookup = ListeningAlbumLookup(facts, budget, now_us)
    group_mbid = current.group["id"]
    group = budget.fetch(mb.album_group, group_mbid)
    if not group:
        raise NoMetadataError("MusicBrainz release group was not found.")
    if group.get("id") != group_mbid:
        raise IdentityConflict("MusicBrainz returned a different release group.")
    if spotify_album:
        context = AlbumContext(current.group["title"], current.group["artist-credit-phrase"], True,
                               group_mbid, spotify_album=spotify_album)
        provider = lookup.provider_claim(context, [])
        if provider is None:
            raise RefreshUnavailable("MusicBrainz could not verify the Spotify album URL.")
        if provider[0] != group_mbid:
            raise IdentityConflict("conflicting_album_claims")
    reference, release, _ = lookup.representative(group)
    return group, reference, release, facts.dependencies()


def _record(library, album, membership):
    """Build the refreshed profile response from current feedback and listen history.

    Args:
        library: Profile-scoped library repository.
        album: Identified album whose persisted response is being built.
        membership: Current profile membership, including rating and notes.
    """
    history = [(listen.legacy_context_json or {}).get("original_listened_at") or iso_time(listen.listened_at_us)
               for listen in library.listens_for(album.id)]
    record = library_record(album, membership, history)
    if album.tracklist_json:
        record["tracklist"] = [
            {**track, "disc_position": medium["position"]}
            for medium in album.tracklist_json["media"] for track in medium["tracks"]
        ]
    return record


def refresh_selection(
    sessions: SessionFactory,
    profile: AuthorizedProfile | OperatorProfile,
    selection: RefreshSelection,
    *,
    spotify_url: str | None = None,
) -> RefreshedAlbum:
    """Refresh an owned album with remote work between independently fenced units.

    Args:
        sessions: Application or operator session factory.
        profile: Authorized owner or pinned operator profile identity.
        selection: Stable album target selected from the profile's library.
        spotify_url: Optional provider album URL to verify against the same group.

    Returns:
        Refreshed album response with the profile's current feedback and listens.
    """
    target = selection.target
    try:
        with sessions() as session:
            begin_read(session)
            user = _profile(session, profile)
            album, membership = ListeningLibraryRepository(session, user.id).require_member(target.album_id)
            if AlbumTarget.from_album(album) != target:
                raise AlbumChanged()
            prior = CatalogAlbum.capture(album)
            owner, membership_id = user.owner_account_id, membership.id
        if prior is None:
            raise NoMetadataError("The album has no verified MusicBrainz release group.")

        now_us = utc_us()
        with sessions() as session:
            group, reference, release, dependencies = _replacement(session, prior, _spotify_id(spotify_url), now_us)
        description = listening_album_description(group, release)
        if not description["artist"] or not description["name"]:
            raise RefreshUnavailable("MusicBrainz did not return usable album metadata.")
        warnings = [] if reference else ["Preserved the current reference because no usable standard tracklist was found."]

        with sessions() as session, listening_write(session):
            user = _profile(session, profile)
            library = ListeningLibraryRepository(session, user.id)
            try:
                album, membership = library.require_member(target.album_id)
            except KeyError:
                raise AlbumChanged() from None
            if (owner != user.owner_account_id or membership_id != membership.id
                    or CatalogAlbum.capture(album) != prior or AlbumTarget.from_album(album) != target
                    or any(CatalogFacts.read(session, key) != expected for key, expected in dependencies)):
                raise AlbumChanged()
            catalog = ListeningCatalogRepository(session)
            catalog.update_description(album, description=description, image_url=listening_cover_url(release),
                                       now_us=now_us, canonical_names=True)
            if reference:
                catalog.set_reference(album.id, user_id=user.id, release_mbid=reference.release_mbid,
                                      tracklist=reference.tracklist, now_us=now_us)
            result = _record(library, album, membership)
    except (mb.MetadataUnavailable, LookupDeferred) as exc:
        log_refresh_failure(target.album_key, exc, album_id=target.album_id)
        raise RefreshUnavailable("MusicBrainz could not provide a complete album lookup.") from None
    except Exception as exc:
        log_refresh_failure(target.album_key, exc, album_id=target.album_id)
        raise

    logger.info("album_metadata_refreshed", album_id=target.album_id, warning_count=len(warnings))
    return RefreshedAlbum(result, warnings)


def refresh_failure(exc: Exception) -> tuple[str, str]:
    """Return safe status and detail for maintenance reports.

    Args:
        exc: Exception to classify without exposing provider payloads or credentials.
    """
    if isinstance(exc, NoMetadataError):
        return "skipped_no_match", str(exc)
    if isinstance(exc, (AlbumChanged, ProfileAuthorityChanged)):
        return "failed", str(exc)
    if isinstance(exc, (mb.NetworkError, mb.MetadataUnavailable, LookupDeferred, RefreshUnavailable)):
        return "failed_network", "MusicBrainz could not provide usable album metadata."
    if isinstance(exc, IdentityConflict):
        return "failed", "The MusicBrainz identity conflicts with the selected album."
    if isinstance(exc, LookupError):
        return "skipped_no_match", "No matching album in this profile."
    return "failed", f"Metadata refresh failed ({type(exc).__name__})."


def log_refresh_failure(key: str, exc: Exception, *, album_id: int | None = None) -> None:
    reason, _ = refresh_failure(exc)
    logger.warning(
        "album_metadata_refresh_failed", album_id=album_id, album_key=key, reason=reason,
        error_type=type(exc).__name__, **database_error_fields(exc),
    )
