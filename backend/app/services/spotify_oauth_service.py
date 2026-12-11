"""Manage Spotify connections across the provider and database boundaries."""

from datetime import datetime, timedelta, timezone
import hashlib
import secrets

import structlog

from sqlalchemy.orm import Session
from spotipy import Spotify
from spotipy.exceptions import SpotifyException

from backend.app.authorization import AuthorizedProfile
from backend.app.clients.spotify_user import create_spotify_oauth
from backend.app.database.repositories.spotify_credentials_repository import (
    SpotifyCredentialsRepository,
)
from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.services.listening.plays import utc_us, iso_time
from backend.app.services.auth import entrypoints as auth
from backend.app.services.spotify_access_service import (
    SpotifySyncAccessUnavailable, require_spotify_sync_access,
)


logger = structlog.get_logger(__name__)

OAUTH_STATE_TTL = timedelta(minutes=10)


def authorize_url(session: Session, *, user_id: int, account_id: int) -> str:
    """Bind an authorization attempt to the profile and its current owner."""
    state = secrets.token_urlsafe(32)
    url = create_spotify_oauth(show_dialog=True).get_authorize_url(state=state)
    SpotifyCredentialsRepository(session).create_oauth_state(
        user_id=user_id,
        account_id=account_id,
        state_hash=_state_hash(state),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    return url


def disconnect_profile(session: Session, profile: AuthorizedProfile) -> None:
    """Recheck ownership and disconnect credentials and acquisition together.

    Args:
        session: Request session, possibly holding an authorization snapshot.
        profile: Authorized destination profile.
    """
    session.rollback()
    with listening_write(session):
        user = auth.require_current_profile(session, profile)
        IngestionSourceRepository(session).disconnect_polling_account(user.id, "spotify", now_us=utc_us())
        SpotifyCredentialsRepository(session).delete_for_user(user.id)


def connect_user_from_callback(session, *, code: str, state: str) -> str:
    """Exchange an authorization code and atomically connect the verified account.

    Args:
        session: Request session for OAuth state and credential changes.
        code: Provider authorization code.
        state: Opaque OAuth state returned by the provider.
    """
    repository = SpotifyCredentialsRepository(session)
    state_hash = _state_hash(state)
    oauth_state, user = _validated_oauth_profile(repository, state_hash, discard_invalid=True)
    user_id, user_slug, profile_uuid = user.id, user.slug, user.profile_uuid
    account_id = oauth_state.account_id
    session.rollback()  # Release the database connection during the provider exchange.

    try:
        token_info = create_spotify_oauth(show_dialog=True).get_access_token(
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

    account_key = spotify_profile.get("id")
    if not isinstance(account_key, str) or not account_key.strip():
        raise LookupError("Spotify did not return a usable account identity.")
    now_us = utc_us()
    with listening_write(session):
        # A disconnect or another callback can invalidate this OAuth attempt
        # while the provider call is in progress.
        _, current = _validated_oauth_profile(repository, state_hash)
        if current.id != user_id or current.slug != user_slug or current.profile_uuid != profile_uuid:
            raise KeyError("Spotify authorization state does not belong to an active profile.")
        if current.owner_account_id != account_id:
            raise KeyError("Spotify authorization state does not belong to an active profile.")
        IngestionSourceRepository(session).connect_polling_account(user_id, "spotify", account_key, now_us=now_us)
        repository.connect_profile(
            user_id=user_id, refresh_token=refresh_token, spotify_user_id=account_key,
            scope=token_info.get("scope"), connected_at=iso_time(now_us),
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
