"""Shared metadata lookup and guarded owner and operator refresh."""

from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.services.auth.entrypoints import read_profile_snapshot

from .lookup import (
    CANONICAL_AUTO_APPLY_CONFIDENCE,
    IMPORT_MATCH_CONFIDENCE,
    get_album_metadata,
    get_album_metadata_for_import_matching,
)
from .records import metadata_match_confidence
from .refresh import (
    OperatorProfile,
    RefreshedAlbum,
    RefreshSelection,
    refresh_failure,
    refresh_selection,
    require_operator_profile,
)

__all__ = [
    "CANONICAL_AUTO_APPLY_CONFIDENCE",
    "IMPORT_MATCH_CONFIDENCE",
    "OperatorProfile",
    "RefreshSelection",
    "get_album_metadata",
    "get_album_metadata_for_import_matching",
    "metadata_match_confidence",
    "pin_operator_profile",
    "refresh_failure",
    "refresh_operator_album",
    "refresh_owned_album",
    "require_operator_profile",
    "select_operator_album",
    "select_operator_library",
]


def refresh_owned_album(
    profile: AuthorizedProfile, sessions: SessionFactory, album_id: int, *, spotify_url: str | None = None,
) -> dict:
    with sessions() as session:
        library = AlbumLibrary(session, read_profile_snapshot(session, profile))
        selection = RefreshSelection.from_album(library.require_member(album_id))
    return refresh_selection(sessions, profile, selection, spotify_url=spotify_url).record


def pin_operator_profile(session: Session, user_slug: str) -> OperatorProfile:
    begin_read(session)
    user = UserRepository(session).require_user_by_slug(user_slug)
    return OperatorProfile(user.id, user.profile_uuid, user.slug)


def select_operator_album(
    session: Session,
    profile: OperatorProfile,
    *,
    artist: str | None = None,
    title: str | None = None,
    key: str | None = None,
) -> RefreshSelection:
    begin_read(session)
    library = AlbumLibrary(session, require_operator_profile(session, profile))
    return RefreshSelection.from_album(library.find_for_refresh(artist=artist, title=title, key=key))


def select_operator_library(session: Session, profile: OperatorProfile) -> list[RefreshSelection]:
    begin_read(session)
    library = AlbumLibrary(session, require_operator_profile(session, profile))
    return [RefreshSelection.from_album(album) for album in library.list_for_refresh()]


def refresh_operator_album(
    sessions: SessionFactory,
    profile: OperatorProfile,
    selection: RefreshSelection,
    *,
    spotify_url: str | None = None,
) -> RefreshedAlbum:
    return refresh_selection(sessions, profile, selection, spotify_url=spotify_url)
