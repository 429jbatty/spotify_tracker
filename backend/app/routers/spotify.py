from urllib.parse import urlencode

import structlog

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import RedirectResponse

from backend.app.config import get_settings
from backend.app.dependencies import AppSession, AppSessions, DetachedOwnedProfile, OwnedProfile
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
from backend.app.services.spotify_tracking.entrypoints import sync_owned_profile

router = APIRouter(tags=["spotify"])
logger = structlog.get_logger(__name__)


@router.post("/users/{user_slug}/spotify/connect", response_model=SpotifyConnectResponse)
def connect_spotify(session: AppSession, profile: OwnedProfile) -> SpotifyConnectResponse:
    """Start Spotify authorization for an eligible profile owned by the caller."""
    try:
        user = auth_service.begin_profile_write(session, profile)
        spotify_access_service.require_spotify_sync_access(user)
        return SpotifyConnectResponse(
            authorize_url=spotify_oauth_service.authorize_url(
                session, user_id=user.id, account_id=profile.actor_account_id,
            )
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except spotify_access_service.SpotifySyncAccessUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/users/{user_slug}/spotify/status", response_model=SpotifyStatus)
def spotify_status(session: AppSession, profile: OwnedProfile) -> SpotifyStatus:
    """Return the owner's connection and latest sync status for a profile."""
    user = auth_service.require_current_profile(session, profile)
    credentials = SpotifyCredentialsRepository(session).get_for_user(user.id)
    eligible = spotify_access_service.is_spotify_sync_eligible(user)
    if credentials is None:
        return SpotifyStatus(
            connected=False,
            spotify_sync_eligible=eligible,
        )

    return SpotifyStatus(
        connected=True,
        spotify_sync_eligible=eligible,
        spotify_user_id=credentials.spotify_user_id,
        connected_at=credentials.connected_at,
        last_successful_sync_at=credentials.last_successful_sync_at,
        last_sync_error=credentials.last_sync_error,
    )


@router.post("/users/{user_slug}/spotify/sync", status_code=status.HTTP_200_OK)
def sync_spotify_now(profile: DetachedOwnedProfile, sessions: AppSessions) -> dict[str, int]:
    """Run a profile sync and return its counts after the checkpoint commits."""
    try:
        return sync_owned_profile(profile, open_session=sessions)
    except TrackingConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except spotify_access_service.SpotifySyncAccessUnavailable as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.delete("/users/{user_slug}/spotify", status_code=status.HTTP_204_NO_CONTENT)
def disconnect_spotify(session: AppSession, profile: OwnedProfile) -> None:
    """Disconnect Spotify and invalidate pending connection attempts."""
    try:
        spotify_oauth_service.disconnect_profile(session, profile)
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
