from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.transactions import begin_read
from backend.app.services.auth import entrypoints as auth


def get_session_factory(request: Request) -> SessionFactory:
    return request.app.state.session_factory


AppSessions = Annotated[SessionFactory, Depends(get_session_factory)]


def get_session(session_factory: AppSessions) -> Iterator[Session]:
    """Provide a request session without changing service-owned transactions."""
    with session_factory() as session:
        yield session


AppSession = Annotated[Session, Depends(get_session)]


BearerAuthorization = Annotated[str | None, Header()]


def authenticated_account(session: AppSession, authorization: BearerAuthorization = None) -> auth.AccountIdentity:
    begin_read(session)
    return auth.require_account(session, authorization=authorization)


AuthenticatedAccount = Annotated[auth.AccountIdentity, Depends(authenticated_account)]


def _authorized_profile(session: Session, user_slug: str, authorization: str | None) -> AuthorizedProfile:
    # A bound reader shares the authorization snapshot with its resource query.
    begin_read(session)
    return auth.require_profile_owner(
        session, user_slug=user_slug, authorization=authorization,
    )


def owned_profile(
    session: AppSession, user_slug: str, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    return _authorized_profile(session, user_slug, authorization)


def detached_owned_profile(
    sessions: AppSessions, user_slug: str, authorization: BearerAuthorization = None,
) -> AuthorizedProfile:
    with sessions() as session:
        return _authorized_profile(session, user_slug, authorization)


OwnedProfile = Annotated[AuthorizedProfile, Depends(owned_profile)]
DetachedOwnedProfile = Annotated[AuthorizedProfile, Depends(detached_owned_profile)]


def owned_album_library(session: AppSession, profile: OwnedProfile) -> AlbumLibrary:
    return AlbumLibrary(session, auth.begin_profile_write(session, profile))


OwnedAlbumLibrary = Annotated[AlbumLibrary, Depends(owned_album_library)]
