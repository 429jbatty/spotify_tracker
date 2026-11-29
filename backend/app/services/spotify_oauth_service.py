"""Manage Spotify connections across the provider and database boundaries."""

from datetime import datetime, timedelta, timezone
import hashlib
import secrets

import structlog

from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from spotipy import Spotify
from spotipy.exceptions import SpotifyException
from spotipy.oauth2 import SpotifyOAuth

from backend.app.authorization import AuthorizedProfile
from backend.app.database.repositories.spotify_credentials_repository import (
    SpotifyCredentialsRepository,
)
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_write
from backend.app.services.auth_service import require_owner_account
from backend.app.services.spotify_access_service import (
    SpotifySyncAccessUnavailable, require_spotify_sync_access,
)


logger = structlog.get_logger(__name__)

SCOPES = ["user-read-recently-played"]
OAUTH_STATE_TTL = timedelta(minutes=10)


def authorize_url(session: Session, *, user_id: int, account_id: int) -> str:
    """Bind an authorization attempt to the profile and its current owner."""
    state = secrets.token_urlsafe(32)
    url = _oauth().get_authorize_url(state=state)
    SpotifyCredentialsRepository(session).create_oauth_state(
        user_id=user_id,
        account_id=account_id,
        state_hash=_state_hash(state),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    return url


def disconnect_profile(session: Session, profile: AuthorizedProfile) -> None:
    """Recheck current profile identity and ownership before disconnecting."""
    session.rollback()
    repository = SpotifyCredentialsRepository(session)
    begin_write(session)
    user = UserRepository(session).find_by_slug(profile.user_slug)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"User not found: {profile.user_slug}")
    require_owner_account(user, profile.actor_account_id)
    if user.id != profile.profile_id or user.profile_uuid != profile.profile_uuid:
        raise LookupError("The Spotify profile changed. Please try again.")
    repository.delete_for_user(profile.profile_id)


def connect_user_from_callback(session, *, code: str, state: str) -> str:
    """Exchange a valid authorization code and recheck the attempt before saving."""
    repository = SpotifyCredentialsRepository(session)
    state_hash = _state_hash(state)
    oauth_state, user = _validated_oauth_profile(repository, state_hash, discard_invalid=True)
    user_id, user_slug, profile_uuid = user.id, user.slug, user.profile_uuid
    account_id = oauth_state.account_id
    session.rollback()  # Release the database connection during the provider exchange.

    try:
        token_info = _oauth().get_access_token(
            code=code,
            as_dict=True,
            check_cache=False,
        )
    except SpotifyException as exc:
        raise LookupError(_friendly_spotify_error(exc)) from None

    refresh_token = token_info.get("refresh_token")
    if not refresh_token:
        raise LookupError("Spotify did not return a refresh token.")

    spotify = Spotify(auth=token_info["access_token"])
    try:
        spotify_profile = spotify.current_user()
    except SpotifyException as exc:
        raise LookupError(_friendly_spotify_error(exc)) from None

    begin_write(session)
    # A disconnect or another successful callback can invalidate this attempt
    # while the provider call is in progress.
    oauth_state, user = _validated_oauth_profile(repository, state_hash)
    if (
        user.id != user_id or user.slug != user_slug or user.profile_uuid != profile_uuid
        or oauth_state.account_id != account_id
    ):
        raise KeyError("Spotify authorization state does not belong to an active profile.")
    repository.connect_profile(
        state=oauth_state,
        refresh_token=refresh_token,
        spotify_user_id=spotify_profile.get("id"),
        scope=token_info.get("scope"),
        connected_at=datetime.now(timezone.utc).isoformat(),
    )
    logger.info("spotify_connection_succeeded", user_id=user_id, profile_slug=user_slug)
    return user_slug


def _validated_oauth_profile(repository, state_hash: str, *, discard_invalid: bool = False):
    oauth_state = repository.find_oauth_state(state_hash)
    if oauth_state is None:
        raise KeyError("Spotify authorization state is invalid or has expired.")
    created_at = datetime.fromisoformat(oauth_state.created_at)
    if created_at < datetime.now(timezone.utc) - OAUTH_STATE_TTL:
        if discard_invalid:
            repository.discard_oauth_state(oauth_state)
        raise KeyError("Spotify authorization state is invalid or has expired.")
    user = repository.oauth_profile(oauth_state)
    if user is None or user.owner_account_id != oauth_state.account_id:
        raise KeyError("Spotify authorization state does not belong to an active profile.")
    try:
        require_spotify_sync_access(user)
    except SpotifySyncAccessUnavailable:
        if discard_invalid:
            repository.discard_oauth_state(oauth_state)
        raise
    return oauth_state, user


def _oauth() -> SpotifyOAuth:
    return SpotifyOAuth(
        client_id=_required_setting("SPOTIFY_CLIENT_ID"),
        client_secret=_required_setting("SPOTIFY_CLIENT_SECRET"),
        redirect_uri=_required_setting("SPOTIFY_REDIRECT_URI"),
        scope=" ".join(SCOPES),
        show_dialog=True,
        cache_handler=None,
    )


def _required_setting(name: str) -> str:
    import os

    value = os.environ.get(name)
    if not value:
        raise LookupError(f"{name} is not configured.")
    return value


def _friendly_spotify_error(exc: SpotifyException) -> str:
    message = (getattr(exc, "msg", None) or "").strip()
    status_code = getattr(exc, "http_status", None)
    lowered = message.lower()

    if "not registered for this application" in lowered:
        return (
            "This Spotify account is not allowed to use the app yet. "
            "Add the account under Spotify Developer Dashboard -> Users and Access, "
            "or move the app out of development mode."
        )

    if status_code == 401:
        return "Spotify rejected the authorization token. Please try connecting again."

    if status_code == 403:
        return (
            "Spotify denied access for this account. "
            "Check the app's Spotify Developer Dashboard settings and allowed users."
        )

    return "Spotify authorization failed."


def _state_hash(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()
