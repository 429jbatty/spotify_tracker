"""Profile library HTTP endpoints backed by the current listening model."""

from fastapi import APIRouter, HTTPException, status

from backend.app.dependencies import (
    AppSession, AppSessions, AuthenticatedAccount, BearerAuthorization, DetachedOwnedProfile, OwnedProfile,
)
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read
from backend.app.schemas import (
    AlbumListenCreate,
    AlbumMergeRequest,
    AlbumMetadataUpdate,
    AlbumRefreshRequest,
    AlbumState,
    CompletedAlbum,
    ManualAlbumCreate,
    UserAlbumFeedbackUpdate,
    User,
    UserCreate,
    UserAlbumTagsUpdate,
)
from backend.app.services.auth import entrypoints as auth
from backend.app.services.library import entrypoints as library_actions
from backend.app.services.metadata.entrypoints import refresh_owned_album
from backend.app.services.listening.plays import utc_us

router = APIRouter(prefix="/users", tags=["users"])


def _user_payload(user) -> dict:
    return {
        "id": user.id,
        "slug": user.slug,
        "display_name": user.display_name,
        "is_active": user.is_active,
    }


@router.get("", response_model=list[User])
def list_users(session: AppSession) -> list:
    return [_user_payload(user) for user in UserRepository(session).list_users()]


@router.post("", response_model=User, status_code=status.HTTP_201_CREATED)
def create_user(session: AppSession, account: AuthenticatedAccount, request: UserCreate) -> User:
    user = auth.create_owned_profile(
        session, account=account, slug=request.slug, display_name=request.display_name,
    )
    return User(**user)


@router.get("/{user_slug}/album-state", response_model=AlbumState)
def get_user_album_state(
    session: AppSession, user_slug: str, authorization: BearerAuthorization = None,
) -> AlbumState:
    try:
        begin_read(session)
        user = UserRepository(session).require_user_by_slug(user_slug)
        include_private = False
        if authorization and user.owner_account_id is not None:
            try:
                include_private = auth.require_account(session, authorization=authorization).id == user.owner_account_id
            except auth.AuthRejected:
                pass
        return AlbumState.model_validate(
            AlbumStateRepository(session, user.id).load(as_of_us=utc_us(), include_private=include_private),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/{user_slug}/export", response_model=AlbumState)
def export_user_album_state(
    session: AppSession,
    profile: OwnedProfile,
) -> AlbumState:
    """Return an owner-only portable snapshot of a profile's album history."""
    user = auth.require_current_profile(session, profile)
    return AlbumState.model_validate(
        AlbumStateRepository(session, user.id).load(as_of_us=utc_us(), include_private=True),
    )


@router.post(
    "/{user_slug}/albums",
    response_model=CompletedAlbum,
    status_code=status.HTTP_201_CREATED,
)
def create_user_album(
    profile: DetachedOwnedProfile,
    sessions: AppSessions,
    request: ManualAlbumCreate,
) -> dict:
    try:
        return library_actions.create_manual_album(
            profile,
            sessions,
            request.model_dump(exclude={"listen_date"}, exclude_none=True),
            listen_date=request.listen_date,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/{user_slug}/albums/{album_id}/listens", response_model=CompletedAlbum)
def add_user_album_listen(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    request: AlbumListenCreate,
) -> dict:
    try:
        return library_actions.add_listen(session, profile, album_id, request.listened_at)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.patch("/{user_slug}/albums/{album_id}/listens/{listen_id}", response_model=CompletedAlbum)
def edit_user_album_listen(
    session: AppSession, profile: OwnedProfile, album_id: int, listen_id: int, request: AlbumListenCreate,
) -> dict:
    try:
        return library_actions.edit_listen(session, profile, album_id, listen_id, request.listened_at)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.delete("/{user_slug}/albums/{album_id}/listens/{listen_id}", response_model=CompletedAlbum)
def delete_user_album_listen(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    listen_id: int,
) -> dict:
    try:
        return library_actions.remove_listen(session, profile, album_id, listen_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/{user_slug}/albums/{album_id}/your-tags", response_model=CompletedAlbum)
def update_user_album_tags(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    request: UserAlbumTagsUpdate,
) -> dict:
    try:
        return library_actions.update_tags(session, profile, album_id, request.your_tags)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.put("/{user_slug}/albums/{album_id}/your-feedback", response_model=CompletedAlbum)
def update_user_album_feedback(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    request: UserAlbumFeedbackUpdate,
) -> dict:
    try:
        return library_actions.update_feedback(
            session, profile, album_id,
            rating=request.rating,
            notes=request.notes,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/{user_slug}/albums/{album_id}/refresh-metadata", response_model=CompletedAlbum)
def refresh_user_album_metadata(
    profile: DetachedOwnedProfile,
    sessions: AppSessions,
    album_id: int,
    request: AlbumRefreshRequest | None = None,
) -> dict:
    try:
        return refresh_owned_album(
            profile, sessions, album_id, spotify_url=request.spotify_url if request else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.patch("/{user_slug}/albums/{album_id}", response_model=CompletedAlbum)
def update_user_album(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    request: AlbumMetadataUpdate,
) -> dict:
    try:
        return library_actions.update_metadata(
            session, profile, album_id,
            request.model_dump(exclude_unset=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/{user_slug}/albums/{album_id}/merge", response_model=CompletedAlbum)
def merge_user_album(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
    request: AlbumMergeRequest,
) -> dict:
    try:
        return library_actions.merge_albums(session, profile, album_id, request.target_album_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.delete("/{user_slug}/albums/{album_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user_album(
    session: AppSession,
    profile: OwnedProfile,
    album_id: int,
) -> None:
    try:
        library_actions.remove_album(session, profile, album_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
