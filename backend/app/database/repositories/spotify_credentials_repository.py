"""Persist Spotify credentials and invalidate stale tracking and OAuth work."""

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.database.models import SpotifyOAuthState, User, UserSpotifyCredentials
from backend.app.database.repositories import spotify_tracking_state
from backend.app.database.transactions import begin_write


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

    def users_with_credentials(self) -> list[User]:
        return list(
            self.session.scalars(
                select(User)
                .join(UserSpotifyCredentials)
                .where(
                    User.is_active.is_(True),
                    User.spotify_sync_enabled.is_(True),
                )
                .order_by(User.display_name, User.slug)
            )
        )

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
        self, *, state: SpotifyOAuthState, refresh_token: str, spotify_user_id: str | None,
        scope: str | None, connected_at: str,
    ) -> None:
        """Commit credentials and clear pending states after a locked callback recheck."""
        begin_write(self.session)
        self._update_credentials(
            user_id=state.user_id, refresh_token=refresh_token, spotify_user_id=spotify_user_id,
            scope=scope, connected_at=connected_at,
        )
        self.session.commit()

    def upsert_credentials(
        self,
        *,
        user_id: int,
        refresh_token: str,
        spotify_user_id: str | None = None,
        scope: str | None = None,
        connected_at: str | None = None,
    ) -> UserSpotifyCredentials:
        begin_write(self.session)
        credentials = self._update_credentials(
            user_id=user_id, refresh_token=refresh_token, spotify_user_id=spotify_user_id,
            scope=scope, connected_at=connected_at,
        )
        self.session.commit()
        return credentials

    def _update_credentials(
        self,
        *,
        user_id: int,
        refresh_token: str,
        spotify_user_id: str | None = None,
        scope: str | None = None,
        connected_at: str | None = None,
    ) -> UserSpotifyCredentials:
        """Stage a connection change together with any progress reset it requires."""
        spotify_user_id = spotify_user_id or None
        account = spotify_tracking_state.read_checkpoint_account(self.session, user_id)
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        if credentials is None:
            credentials = UserSpotifyCredentials(
                user_id=user_id,
                refresh_token=refresh_token,
            )
            self.session.add(credentials)

        # Only a known match can reuse the old account's cursor and partials.
        # Completed listens belong to the profile and survive the transition.
        if not account.is_recorded or spotify_user_id is None or account.spotify_user_id != spotify_user_id:
            spotify_tracking_state.stage_progress(self.session, user_id, cursor=None, partials={})
            spotify_tracking_state.stage_checkpoint_account(self.session, user_id, spotify_user_id)
            credentials.last_successful_sync_at = None
        spotify_tracking_state.stage_generation(self.session, user_id)
        self._discard_pending_states(user_id)

        credentials.refresh_token = refresh_token
        credentials.spotify_user_id = spotify_user_id
        credentials.scope = scope
        credentials.connected_at = connected_at
        credentials.last_sync_error = None
        return credentials

    def delete_for_user(self, user_id: int) -> None:
        """Retain listening progress and cancel pending callbacks even without credentials."""
        begin_write(self.session)
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        if credentials is not None:
            self.session.delete(credentials)
            spotify_tracking_state.stage_generation(self.session, user_id)
        self._discard_pending_states(user_id)
        self.session.commit()

    def _discard_pending_states(self, user_id: int) -> None:
        self.session.execute(delete(SpotifyOAuthState).where(SpotifyOAuthState.user_id == user_id))
