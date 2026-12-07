"""Profile lookup, identity checks and dependency-ordered profile erasure."""

from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile
from backend.app.database.models import (
    AlbumCreditFact, ProfileOwnershipAssignment, SpotifyOAuthState, User, UserAppState, UserSpotifyCredentials,
)
from backend.app.database.models.listening import (
    AlbumAttempt, AttemptEvent, IngestionSource, ListeningAlbum, ListeningAlbumListen,
    ListeningImportLog, ListeningUserAlbum, RecordingManualMapping, SongEvent,
)
from backend.app.database.repositories.listening.transaction import require_write


@dataclass
class DeleteUserResult:
    found: bool
    deleted_user_slug: str | None = None
    deleted_user_id: int | None = None
    counts: dict[str, int] | None = None


class UserRepository:
    def __init__(self, session: Session):
        self.session = session

    def stage_user(
        self,
        *,
        slug: str,
        display_name: str,
        owner_account_id: int | None = None,
    ) -> User:
        normalized_slug = _normalize_slug(slug)
        if self.find_by_slug(normalized_slug):
            raise ValueError(f"User already exists: {normalized_slug}")

        user = User(
            slug=normalized_slug,
            display_name=display_name,
            is_active=True,
            owner_account_id=owner_account_id,
        )
        self.session.add(user)
        self.session.flush()
        return user

    def find_by_slug(self, stored_slug: str) -> User | None:
        return self.session.scalars(select(User).where(User.slug == stored_slug)).first()

    def find_owned_identity(self, profile: AuthorizedProfile) -> User | None:
        return self.session.scalars(
            select(User).where(
                User.id == profile.profile_id,
                User.profile_uuid == profile.profile_uuid,
                User.owner_account_id == profile.actor_account_id,
            ).execution_options(populate_existing=True)
        ).one_or_none()

    def get_user_by_id(self, user_id: int) -> User | None:
        """Find the profile with the exact internal ID selected by a job."""
        return self.session.get(User, user_id)

    def get_user_by_slug(self, slug: str) -> User | None:
        return self.find_by_slug(_normalize_slug(slug))

    def require_user_by_slug(self, slug: str) -> User:
        user = self.get_user_by_slug(slug)
        if user is None:
            raise KeyError(f"User not found: {slug}")
        return user

    def list_users(self, active_only: bool = True) -> list[User]:
        query = select(User).order_by(User.display_name, User.slug)
        if active_only:
            query = query.where(User.is_active.is_(True))
        return list(self.session.scalars(query))


    def delete_profile(self, slug: str, *, now_us: int) -> DeleteUserResult:
        """Delete one profile and its owned rows in foreign-key dependency order.

        Args:
            slug: Operator-selected profile identifier.
            now_us: UTC timestamp used when sealing remaining automatic removals.
        """
        require_write(self.session)
        user = self.get_user_by_slug(slug)
        if user is None:
            return DeleteUserResult(found=False)
        user_id, user_slug = user.id, user.slug
        source_ids = select(IngestionSource.id).where(IngestionSource.user_id == user_id)
        private_ids = select(ListeningAlbum.id).where(ListeningAlbum.owner_user_id == user_id)

        # The delete trigger requires a removal time for automatic history. Raw
        # evidence is erased in this same unit, so no replay exclusion is needed.
        self.session.execute(update(AlbumAttempt).where(
            AlbumAttempt.user_id == user_id, AlbumAttempt.published_at_us.is_not(None),
            AlbumAttempt.removed_at_us.is_(None),
        ).values(removed_at_us=func.max(now_us, AlbumAttempt.published_at_us)))
        ordered = (
            (ListeningAlbumListen, ListeningAlbumListen.user_id == user_id),
            (AttemptEvent, AttemptEvent.user_id == user_id),
            (AlbumAttempt, AlbumAttempt.user_id == user_id),
            (ListeningUserAlbum, ListeningUserAlbum.user_id == user_id),
            (SongEvent, SongEvent.user_id == user_id),
            (ListeningImportLog, ListeningImportLog.import_session_id.in_(source_ids)),
            (IngestionSource, IngestionSource.user_id == user_id),
            (RecordingManualMapping, RecordingManualMapping.user_id == user_id),
            (AlbumCreditFact, AlbumCreditFact.album_id.in_(private_ids)),
            (ListeningAlbum, ListeningAlbum.owner_user_id == user_id),
            (UserSpotifyCredentials, UserSpotifyCredentials.user_id == user_id),
            (SpotifyOAuthState, SpotifyOAuthState.user_id == user_id),
            (ProfileOwnershipAssignment, ProfileOwnershipAssignment.user_id == user_id),
            (UserAppState, UserAppState.user_id == user_id),
            (User, User.id == user_id),
        )
        counts = {model.__table__.name: _delete_count(self.session, delete(model).where(where))
                  for model, where in ordered}
        return DeleteUserResult(True, user_slug, user_id, counts)


def _normalize_slug(slug: str) -> str:
    return slug.strip().casefold().replace(" ", "-")


def _delete_count(session: Session, statement) -> int:
    result = session.execute(statement)
    return int(result.rowcount or 0)
