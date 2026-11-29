from urllib.parse import urlencode

import structlog

from fastapi import APIRouter, Header, HTTPException, status
from fastapi.responses import RedirectResponse

from backend.app.config import get_settings
from backend.app.dependencies import AppSession, AppSessions
from backend.app.database.repositories.spotify_credentials_repository import (
    SpotifyCredentialsRepository,
)
from backend.app.schemas import SpotifyConnectResponse, SpotifyStatus
from backend.app.services import (
    auth_service,
    spotify_access_service,
    spotify_oauth_service,
)
from backend.app.services.spotify_tracking.models import TrackingConflict
from backend.app.services.spotify_tracking_service import run_tracking_for_user

router = APIRouter(tags=["spotify"])
logger = structlog.get_logger(__name__)


@router.post("/users/{user_slug}/spotify/connect", response_model=SpotifyConnectResponse)
def connect_spotify(
    session: AppSession,
    user_slug: str,
    authorization: str | None = Header(default=None),
) -> SpotifyConnectResponse:
    """Start Spotify authorization for an eligible profile owned by the caller.

    Args:
        session: Request-scoped database session for authorization and OAuth state.
        user_slug: Profile to connect.
        authorization: Bearer token identifying the profile owner.

    Returns:
        A response containing the Spotify authorization URL.
    """
    try:
        user = auth_service.require_profile_owner(
            session,
            user_slug=user_slug,
            authorization=authorization,
        )
        spotify_access_service.require_spotify_sync_access(user)
        response = SpotifyConnectResponse(
            authorize_url=spotify_oauth_service.authorize_url(
                session,
                user_id=user.id,
                account_id=user.owner_account_id,
            )
        )
        return response
    except (KeyError, LookupError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except spotify_access_service.SpotifySyncAccessUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/users/{user_slug}/spotify/status", response_model=SpotifyStatus)
def spotify_status(
    session: AppSession,
    user_slug: str,
    authorization: str | None = Header(default=None),
) -> SpotifyStatus:
    """Return the owner's connection and latest sync status for a profile.

    Args:
        session: Request-scoped database session.
        user_slug: Profile whose Spotify status is requested.
        authorization: Bearer token identifying the profile owner.

    Returns:
        Connection, eligibility, and sync status for the profile.
    """
    try:
        user = auth_service.require_profile_owner(
            session,
            user_slug=user_slug,
            authorization=authorization,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    credentials = SpotifyCredentialsRepository(session).get_for_user(user.id)
    if credentials is None:
        return SpotifyStatus(
            connected=False,
            spotify_sync_eligible=user.spotify_sync_enabled,
        )

    return SpotifyStatus(
        connected=True,
        spotify_sync_eligible=user.spotify_sync_enabled,
        spotify_user_id=credentials.spotify_user_id,
        connected_at=credentials.connected_at,
        last_successful_sync_at=credentials.last_successful_sync_at,
        last_sync_error=credentials.last_sync_error,
    )


@router.post("/users/{user_slug}/spotify/sync", status_code=status.HTTP_200_OK)
def sync_spotify_now(
    session: AppSession,
    session_factory: AppSessions,
    user_slug: str,
    authorization: str | None = Header(default=None),
) -> dict[str, int]:
    """Run a profile sync and return its counts after the checkpoint commits.

    Authorization uses the request session. Tracking uses fresh sessions from
    the application factory for its snapshot and guarded checkpoint.

    Args:
        session: Request-scoped session used to authorize the profile owner.
        session_factory: Application factory for tracking's database sessions.
        user_slug: Profile to sync.
        authorization: Bearer token identifying the profile owner.

    Returns:
        Counts of fetched tracks, completed albums, and the net album change.
    """
    try:
        user = auth_service.require_profile_owner(
            session,
            user_slug=user_slug,
            authorization=authorization,
        )
        spotify_access_service.require_spotify_sync_access(user)
        # Pass the authorized identities so tracking can recheck ownership at commit.
        profile_id, actor_account_id = user.id, user.owner_account_id
        # Release the authorization session. Tracking uses this app's factory
        # for separate snapshot and checkpoint transactions.
        session.close()
        return run_tracking_for_user(
            user_slug, open_session=session_factory,
            profile_id=profile_id, actor_account_id=actor_account_id,
        )
    except TrackingConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except spotify_access_service.SpotifySyncAccessUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.delete("/users/{user_slug}/spotify", status_code=status.HTTP_204_NO_CONTENT)
def disconnect_spotify(
    session: AppSession,
    user_slug: str,
    authorization: str | None = Header(default=None),
) -> None:
    """Disconnect Spotify and invalidate pending connection attempts.

    Args:
        session: Request-scoped database session.
        user_slug: Profile to disconnect.
        authorization: Bearer token identifying the profile owner.
    """
    try:
        spotify_oauth_service.disconnect_profile(session, user_slug=user_slug, authorization=authorization)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/spotify/callback")
def spotify_callback(session: AppSession, code: str | None = None, state: str | None = None) -> RedirectResponse:
    """Complete Spotify authorization and redirect to the frontend profile.

    Args:
        session: Request-scoped session for validating state and saving credentials.
        code: Authorization code returned by Spotify.
        state: OAuth state used to identify and validate the connection request.

    Returns:
        A redirect response to the frontend after a successful connection.
    """
    if not code or not state:
        logger.warning("spotify_connection_failed", reason="invalid_request")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Spotify callback is missing code or state.",
        )

    try:
        user_slug = spotify_oauth_service.connect_user_from_callback(
            session,
            code=code,
            state=state,
        )
    except (KeyError, LookupError) as exc:
        logger.warning("spotify_connection_failed", reason="invalid_state" if isinstance(exc, KeyError) else "provider_unavailable")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except spotify_access_service.SpotifySyncAccessUnavailable as exc:
        logger.warning("spotify_connection_failed", reason="access_denied")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    redirect_url = _frontend_redirect(
        {
            "spotify": "connected",
            "user": user_slug,
        }
    )
    return RedirectResponse(redirect_url)


def _frontend_redirect(params: dict[str, str]) -> str:
    settings = get_settings()
    return f"{settings.frontend_origin}/?{urlencode(params)}"
