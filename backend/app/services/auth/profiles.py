"""Profile ownership policy and operator assignment workflows."""

import structlog
from sqlalchemy.orm import Session

from backend.app.authorization import AuthorizedProfile, ProfileAuthorityChanged, normalize_account_email
from backend.app.database.models import Account, User
from backend.app.database.repositories.account_repository import AccountRepository
from backend.app.database.repositories.user_repository import UserRepository
from backend.app.database.transactions import begin_read, begin_write

from .models import AuthRejected
from .sessions import require_account, utc_now

logger = structlog.get_logger(__name__)


def require_profile_owner(session: Session, *, user_slug: str, authorization: str | None) -> AuthorizedProfile:
    user = UserRepository(session).find_by_slug(user_slug.strip().casefold())
    if user is None:
        raise AuthRejected("profile_not_found", f"User not found: {user_slug}")
    actor_account_id = require_account(session, authorization=authorization).id
    if user.owner_account_id != actor_account_id:
        logger.warning(
            "profile_access_denied", user_id=user.id, actor_account_id=actor_account_id, reason="not_owner",
        )
        raise AuthRejected("not_owner", "You do not own this profile.")
    return AuthorizedProfile(user.id, user.profile_uuid, user.slug, actor_account_id)


def require_current_profile(session: Session, profile: AuthorizedProfile) -> User:
    user = UserRepository(session).find_owned_identity(profile)
    if user is None:
        raise ProfileAuthorityChanged()
    return user


def read_profile_snapshot(session: Session, profile: AuthorizedProfile) -> User:
    begin_read(session)
    return require_current_profile(session, profile)


def begin_profile_write(session: Session, profile: AuthorizedProfile) -> User:
    # Authorization may have opened a read snapshot. Call before staging writes.
    session.rollback()
    begin_write(session)
    return require_current_profile(session, profile)


def stage_owned_profile(session: Session, *, account_id: int, slug: str, display_name: str) -> User:
    if AccountRepository(session).owned_profile(account_id) is not None:
        raise AuthRejected("duplicate_owner", "This Google account already owns a profile.")
    try:
        return UserRepository(session).stage_user(slug=slug, display_name=display_name, owner_account_id=account_id)
    except ValueError as exc:
        raise AuthRejected("duplicate_slug", str(exc)) from None


def bind_profile_owner(session: Session, *, user_slug: str, account_email: str) -> User:
    with session.begin():
        begin_write(session)
        repository = AccountRepository(session)
        user = _operator_profile(session, user_slug)
        account = repository.find_by_email(normalize_account_email(account_email))
        if account is None or not account.google_subject:
            raise ValueError("Account not found or has not signed in with Google yet.")
        _assign_owner(repository, user=user, account=account, assigned_by="operator_cli")
    return user


def unbind_profile_owner(session: Session, *, user_slug: str) -> User:
    """Remove the current owner while preserving both records and profile history."""
    with session.begin():
        begin_write(session)
        user = _operator_profile(session, user_slug)
        if user.owner_account_id is not None:
            AccountRepository(session).remove_profile_owner(user)
    return user


def prebind_profile_owner(session: Session, *, user_slug: str, account_email: str) -> User:
    """Assign an existing profile to an email before its first Google sign-in."""
    with session.begin():
        begin_write(session)
        repository = AccountRepository(session)
        user = _operator_profile(session, user_slug)
        email = normalize_account_email(account_email)
        if user.owner_account_id is not None:
            account = repository.find_by_id(user.owner_account_id)
            if account is not None and account.email == email:
                return user
            raise ValueError(f"Profile {user.slug} is already assigned to another account.")

        account = repository.find_by_email(email)
        if account is None:
            account = repository.create_account(email=email, created_at=utc_now())
        _assign_owner(repository, user=user, account=account, assigned_by="operator_prebind")
    return user


def _operator_profile(session: Session, user_slug: str) -> User:
    user = UserRepository(session).find_by_slug(user_slug.strip().casefold())
    if user is None:
        raise ValueError(f"Profile not found: {user_slug}")
    return user


def _assign_owner(
    repository: AccountRepository, *, user: User, account: Account, assigned_by: str,
) -> None:
    if user.owner_account_id == account.id:
        return
    if user.owner_account_id is not None:
        raise ValueError(f"Profile {user.slug} is already assigned to another account.")
    existing_profile = repository.owned_profile(account.id)
    if existing_profile is not None:
        raise ValueError(f"Account {account.email} already owns profile {existing_profile.slug}.")
    repository.assign_profile_owner(user=user, account=account, assigned_at=utc_now(), assigned_by=assigned_by)
