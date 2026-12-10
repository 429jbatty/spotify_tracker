"""Shared metadata lookup and guarded owner and operator refresh."""

from sqlalchemy.orm import Session

from backend.app.observability import observed, stage
from backend.app.observability.measurements import measured

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.listening_library_repository import ListeningLibraryRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.services.auth.entrypoints import read_profile_snapshot

from .refresh import (
    OperatorProfile,
    RefreshedAlbum,
    RefreshSelection,
    refresh_failure,
    refresh_selection,
    require_operator_profile,
)

__all__ = [
    "OperatorProfile",
    "RefreshSelection",
    "pin_operator_profile",
    "refresh_failure",
    "refresh_operator_album",
    "refresh_owned_album",
    "require_operator_profile",
    "select_operator_album",
    "select_operator_library",
]


@observed("metadata_refresh", trigger="manual", context=lambda profile, sessions, album_id, **kwargs: {"user_id": profile.profile_id, "album_id": album_id})
def refresh_owned_album(
    profile: AuthorizedProfile, sessions: SessionFactory, album_id: int, *, spotify_url: str | None = None,
) -> dict:
    """Refresh one owned album after pinning its current identity.

    Args:
        profile: Authorized owner whose authority is rechecked before commit.
        sessions: Application session factory for read and write units.
        album_id: Stable ID of an album in the profile's library.
        spotify_url: Optional Spotify URL verified within the same release group.

    Returns:
        Updated album response preserving profile feedback and listen history.
    """
    with stage("read_target", detail=True):
        with sessions() as session:
            user = read_profile_snapshot(session, profile)
            album, _ = ListeningLibraryRepository(session, user.id).require_member(album_id)
            selection = RefreshSelection.from_album(album)
    return refresh_selection(sessions, profile, selection, spotify_url=spotify_url).record


def pin_operator_profile(session: Session, user_slug: str) -> OperatorProfile:
    """Capture permanent profile identity for an authorized maintenance command.

    Args:
        session: Caller-owned read session.
        user_slug: Exact profile slug selected by the operator.
    """
    begin_read(session)
    user = UserRepository(session).require_user_by_slug(user_slug)
    return OperatorProfile(user.id, user.profile_uuid, user.slug)


@measured("read_target")
def select_operator_album(
    session: Session,
    profile: OperatorProfile,
    *,
    artist: str | None = None,
    title: str | None = None,
    album_id: int | None = None,
) -> RefreshSelection:
    """Select one library album and reject ambiguous display-name matches.

    Args:
        session: Caller-owned SQLAlchemy session for the stated read or write unit.
        profile: Pinned authorized owner or operator profile identity.
        artist: Optional artist text for exact, unambiguous operator selection.
        title: Submitted album title used for bounded public candidate selection.
        album_id: Stable album ID selected directly by the operator.
    """
    begin_read(session)
    library = ListeningLibraryRepository(session, require_operator_profile(session, profile).id)
    if album_id is not None:
        album, _ = library.require_member(album_id)
        return RefreshSelection.from_album(album)
    albums = library.member_albums()
    if artist and title:
        matches = [album for album in albums if (album.artist.casefold(), album.name.casefold()) ==
                   (artist.casefold(), title.casefold())]
    else:
        raise ValueError("Select an album ID or specify its artist and title.")
    if len(matches) > 1:
        raise ValueError("Multiple albums match. Select a stable album ID.")
    if not matches:
        raise KeyError("Album not found in profile library.")
    return RefreshSelection.from_album(matches[0])


def select_operator_library(session: Session, profile: OperatorProfile) -> list[RefreshSelection]:
    """Snapshot stable refresh targets from one current profile library.

    Args:
        session: Caller-owned read session.
        profile: Permanent profile identity pinned before enumeration.
    """
    begin_read(session)
    library = ListeningLibraryRepository(session, require_operator_profile(session, profile).id)
    return [RefreshSelection.from_album(album) for album in library.member_albums()]


@observed("metadata_refresh", trigger="operator", context=lambda sessions, profile, selection, **kwargs: {"user_id": profile.id, "album_id": selection.target.album_id})
def refresh_operator_album(
    sessions: SessionFactory,
    profile: OperatorProfile,
    selection: RefreshSelection,
    *,
    spotify_url: str | None = None,
) -> RefreshedAlbum:
    """Refresh a stable operator-selected target through the guarded workflow.

    Args:
        sessions: Application session factory.
        profile: Permanent operator-selected profile identity.
        selection: Stable album target captured before remote work.
        spotify_url: Optional Spotify URL verified within the same release group.
    """
    return refresh_selection(sessions, profile, selection, spotify_url=spotify_url)
