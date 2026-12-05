"""Persist Spotify credentials and invalidate stale tracking and OAuth work."""

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.database.models import SpotifyOAuthState, User, UserSpotifyCredentials
from backend.app.database.listening_validation import nonblank
from backend.app.database.repositories.listening.transaction import require_write


class SpotifyCredentialsRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_for_user(self, user_id: int) -> UserSpotifyCredentials | None:
        return self.session.get(UserSpotifyCredentials, user_id)

    def stage_sync_success(self, user_id: int, *, synced_at: str) -> None:
        """Stage successful sync status for the credential row checked by the caller."""
        credentials = self.session.get(UserSpotifyCredentials, user_id)
        credentials.last_successful_sync_at = synced_at
        credentials.last_sync_error = None

    def stage_sync_error(self, user_id: int, *, message: str) -> None:
        """Stage an error on the credential row checked by the caller."""
        credentials = self.session.get(UserSpotifyCredentials, user_id)
        credentials.last_sync_error = message

    def create_oauth_state(
        self, *, user_id: int, account_id: int, state_hash: str, created_at: str,
    ) -> None:
        self.session.add(SpotifyOAuthState(
            user_id=user_id, account_id=account_id, state_hash=state_hash, created_at=created_at,
        ))
        self.session.commit()

    def find_oauth_state(self, state_hash: str) -> SpotifyOAuthState | None:
        return self.session.scalars(
            select(SpotifyOAuthState).where(SpotifyOAuthState.state_hash == state_hash)
        ).one_or_none()

    def oauth_profile(self, state: SpotifyOAuthState) -> User | None:
        return self.session.get(User, state.user_id)

    def discard_oauth_state(self, state: SpotifyOAuthState) -> None:
        self.session.delete(state)
        self.session.commit()

    def connect_profile(
        self, *, user_id: int, refresh_token: str, spotify_user_id: str | None,
        scope: str | None, connected_at: str,
    ) -> None:
        """Stage protected credentials for the account verified by OAuth.

        Args:
            user_id: Owning profile.
            refresh_token: Protected Spotify refresh token.
            spotify_user_id: Verified provider account.
            scope: Granted OAuth scope.
            connected_at: Time of authorization.
        """
        require_write(self.session)
        nonblank(spotify_user_id)
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        if credentials is None:
            credentials = UserSpotifyCredentials(user_id=user_id, refresh_token=refresh_token)
            self.session.add(credentials)
        if credentials.spotify_user_id != spotify_user_id:
            credentials.last_successful_sync_at = None
        self._discard_pending_states(user_id)

        credentials.refresh_token = refresh_token
        credentials.spotify_user_id = spotify_user_id
        credentials.scope = scope
        credentials.connected_at = connected_at
        credentials.last_sync_error = None

    def delete_for_user(self, user_id: int) -> None:
        """Stage removal of credentials and invalidation of pending OAuth callbacks.

        Args:
            user_id: Owning profile.
        """
        require_write(self.session)
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        if credentials is not None:
            self.session.delete(credentials)
        self._discard_pending_states(user_id)

    def _discard_pending_states(self, user_id: int) -> None:
        self.session.execute(delete(SpotifyOAuthState).where(SpotifyOAuthState.user_id == user_id))
