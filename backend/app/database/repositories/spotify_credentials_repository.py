"""Persist Spotify credentials and invalidate stale tracking and OAuth work."""

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from backend.app.database.models import SpotifyOAuthState, User, UserSpotifyCredentials
from backend.app.database.repositories.spotify_tracking_repository import SpotifyTrackingRepository


class SpotifyCredentialsRepository:
    def __init__(self, session: Session):
        self.session = session
        self._tracking = SpotifyTrackingRepository(session)

    def begin_write(self) -> None:
        self._tracking.begin_write()

    def get_for_user(self, user_id: int) -> UserSpotifyCredentials | None:
        return self.session.get(UserSpotifyCredentials, user_id)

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
        self.begin_write()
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
        self.begin_write()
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
        account = self._tracking.read_checkpoint_account(user_id)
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
            self._tracking.stage_progress(user_id, cursor=None, partials={})
            self._tracking.stage_checkpoint_account(user_id, spotify_user_id)
            credentials.last_successful_sync_at = None
        self._tracking.stage_generation(user_id)
        self._discard_pending_states(user_id)

        credentials.refresh_token = refresh_token
        credentials.spotify_user_id = spotify_user_id
        credentials.scope = scope
        credentials.connected_at = connected_at
        credentials.last_sync_error = None
        return credentials

    def delete_for_user(self, user_id: int) -> None:
        """Retain listening progress and cancel pending callbacks even without credentials."""
        self.begin_write()
        credentials = self.session.get(UserSpotifyCredentials, user_id, populate_existing=True)
        if credentials is not None:
            self.session.delete(credentials)
            self._tracking.stage_generation(user_id)
        self._discard_pending_states(user_id)
        self.session.commit()

    def _discard_pending_states(self, user_id: int) -> None:
        self.session.execute(delete(SpotifyOAuthState).where(SpotifyOAuthState.user_id == user_id))
