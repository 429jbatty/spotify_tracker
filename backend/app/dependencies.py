from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.models import Account
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository
from backend.app.database.repositories.user_repository import DEFAULT_USER_SLUG
from backend.app.services import auth_service


def get_session_factory(request: Request) -> SessionFactory:
    return request.app.state.session_factory


AppSessions = Annotated[SessionFactory, Depends(get_session_factory)]


def get_session(session_factory: AppSessions) -> Iterator[Session]:
    """Provide a request session without changing service-owned transactions."""
    with session_factory() as session:
        yield session


AppSession = Annotated[Session, Depends(get_session)]


BearerAuthorization = Annotated[str | None, Header()]


def authenticated_account(session: AppSession, authorization: BearerAuthorization = None) -> Account:
    return auth_service.require_account(session, authorization=authorization)


AuthenticatedAccount = Annotated[Account, Depends(authenticated_account)]


def _authorized_profile(session: Session, user_slug: str, authorization: str | None) -> AuthorizedProfile:
    # A bound reader shares the authorization snapshot with its resource query.
    SpotifyTrackingRepository(session).begin_read()
    return auth_service.require_profile_owner(
        session, user_slug=user_slug, authorization=authorization,
    )


def owned_profile(
    session: AppSession, user_slug: str, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    return _authorized_profile(session, user_slug, authorization)


def owned_default_profile(
    session: AppSession, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    return _authorized_profile(session, DEFAULT_USER_SLUG, authorization)


def detached_owned_profile(
    sessions: AppSessions, user_slug: str, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    with sessions() as session:
        return _authorized_profile(session, user_slug, authorization)


def detached_owned_default_profile(
    sessions: AppSessions, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    with sessions() as session:
        return _authorized_profile(session, DEFAULT_USER_SLUG, authorization)


OwnedProfile = Annotated[AuthorizedProfile, Depends(owned_profile)]
OwnedDefaultProfile = Annotated[AuthorizedProfile, Depends(owned_default_profile)]
DetachedOwnedProfile = Annotated[AuthorizedProfile, Depends(detached_owned_profile)]
DetachedOwnedDefaultProfile = Annotated[AuthorizedProfile, Depends(detached_owned_default_profile)]


def owned_album_library(session: AppSession, profile: OwnedProfile) -> AlbumLibrary:
    return AlbumLibrary(session, auth_service.begin_profile_write(session, profile))


def owned_default_album_library(session: AppSession, profile: OwnedDefaultProfile) -> AlbumLibrary:
    return AlbumLibrary(session, auth_service.begin_profile_write(session, profile))


OwnedAlbumLibrary = Annotated[AlbumLibrary, Depends(owned_album_library)]
OwnedDefaultAlbumLibrary = Annotated[AlbumLibrary, Depends(owned_default_album_library)]
