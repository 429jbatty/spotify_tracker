from fastapi import APIRouter, HTTPException, status

from backend.app.services import metadata_refresh_logging
from backend.app.dependencies import (
    AppSession, AppSessions, AuthenticatedAccount, DetachedOwnedProfile, OwnedAlbumLibrary, OwnedProfile,
)
from backend.app.database.repositories.album_library import AlbumLibrary
from backend.app.database.repositories.album_state import AlbumStateRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.services.manual_album_service import (
    add_manual_album_listen, create_manual_album, delete_manual_album, delete_manual_album_listen,
    update_manual_album_feedback, update_manual_album_tags,
)
from backend.app.schemas import (
    AlbumListenCreate,
    AlbumListenDelete,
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
from backend.app.services import auth_service

router = APIRouter(prefix="/users", tags=["users"])
DUPLICATE_KEY_PREFIX = "Album key already exists: "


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
    try:
        user = auth_service.create_owned_profile(
            session, account=account, slug=request.slug, display_name=request.display_name,
        )
        return User(**_user_payload(user))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{user_slug}/album-state", response_model=AlbumState)
def get_user_album_state(session: AppSession, user_slug: str) -> AlbumState:
    try:
        user = UserRepository(session).require_user_by_slug(user_slug)
        return AlbumState.model_validate(AlbumStateRepository(session, user).load())
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/{user_slug}/export", response_model=AlbumState)
def export_user_album_state(
    session: AppSession,
    profile: OwnedProfile,
) -> AlbumState:
    """Return an owner-only portable snapshot of a profile's album history."""
    user = auth_service.require_current_profile(session, profile)
    return AlbumState.model_validate(AlbumStateRepository(session, user).load())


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
        return create_manual_album(profile, sessions, request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.post("/{user_slug}/albums/{album_id}/listens", response_model=CompletedAlbum)
def add_user_album_listen(
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: AlbumListenCreate,
) -> dict:
    try:
        return add_manual_album_listen(repository, album_id, request.listened_at)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/{user_slug}/albums/{album_id}/listens", response_model=CompletedAlbum)
def delete_user_album_listen(
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: AlbumListenDelete,
) -> dict:
    try:
        return delete_manual_album_listen(repository, album_id, request.listened_at)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/{user_slug}/albums/{album_id}/your-tags", response_model=CompletedAlbum)
def update_user_album_tags(
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: UserAlbumTagsUpdate,
) -> dict:
    try:
        return update_manual_album_tags(repository, album_id, request.your_tags)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.put("/{user_slug}/albums/{album_id}/your-feedback", response_model=CompletedAlbum)
def update_user_album_feedback(
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: UserAlbumFeedbackUpdate,
) -> dict:
    try:
        return update_manual_album_feedback(
            repository,
            album_id,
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
        return metadata_refresh_logging.refresh_album(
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
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: AlbumMetadataUpdate,
) -> dict:
    try:
        return repository.patch_metadata(
            album_id,
            request.model_dump(exclude_unset=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=_duplicate_album_detail(repository, exc),
        ) from exc


def _duplicate_album_detail(repository: AlbumLibrary, error: ValueError) -> str | dict:
    message = str(error)
    if not message.startswith(DUPLICATE_KEY_PREFIX):
        return message

    album_key = message.removeprefix(DUPLICATE_KEY_PREFIX)
    try:
        target = repository.catalog.require_by_key(album_key)
        target_album = repository.record_for(repository.require_member(target.id))
    except KeyError:
        return message

    return {"code": "duplicate_album_key", "message": message, "target_album": target_album}


@router.post("/{user_slug}/albums/{album_id}/merge", response_model=CompletedAlbum)
def merge_user_album(
    repository: OwnedAlbumLibrary,
    album_id: int,
    request: AlbumMergeRequest,
) -> dict:
    try:
        return repository.merge(album_id, request.target_album_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.delete("/{user_slug}/albums/{album_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user_album(
    repository: OwnedAlbumLibrary,
    album_id: int,
) -> None:
    try:
        delete_manual_album(repository, album_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
