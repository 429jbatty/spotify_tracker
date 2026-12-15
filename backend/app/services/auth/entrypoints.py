"""Authentication and profile access operations for routes, workflows, and commands."""

from sqlalchemy.orm import Session

from backend.app.database.repositories.product_events import record
from backend.app.database.repositories.account_repository import AccountRepository
from backend.app.database.transactions import begin_write

from .google_sign_in import begin_google_sign_in, cancel_google_sign_in, complete_google_sign_in
from .models import AccountIdentity, AuthRejected
from .profiles import (
    begin_profile_write,
    bind_profile_owner,
    prebind_profile_owner,
    read_profile_snapshot,
    require_current_profile,
    require_profile_owner,
    stage_owned_profile,
    unbind_profile_owner,
)
from .sessions import bearer_token, require_account, token_hash

__all__ = [
    "AccountIdentity",
    "AuthRejected",
    "account_payload",
    "begin_google_sign_in",
    "begin_profile_write",
    "bind_profile_owner",
    "cancel_google_sign_in",
    "complete_google_sign_in",
    "create_owned_profile",
    "prebind_profile_owner",
    "read_profile_snapshot",
    "require_account",
    "require_current_profile",
    "require_profile_owner",
    "revoke_session",
    "unbind_profile_owner",
]


def account_payload(session: Session, account: AccountIdentity) -> dict:
    profiles = AccountRepository(session).profile_names_for_account(account.id)
    return {
        "email": account.email,
        "profiles": [{"slug": slug, "display_name": display_name} for slug, display_name in profiles],
    }


def revoke_session(session: Session, *, authorization: str | None) -> None:
    token = bearer_token(authorization)
    if token is not None:
        with session.begin():
            AccountRepository(session).revoke_session(token_hash(token))


def create_owned_profile(
    session: Session, *, account: AccountIdentity, slug: str, display_name: str,
) -> dict:
    # The bearer lookup has a read snapshot. Acquire a fresh write lock for creation.
    session.rollback()
    with session.begin():
        begin_write(session)
        user = stage_owned_profile(session, account_id=account.id, slug=slug, display_name=display_name)
        record(session, "profile_created", user_id=user.id, account_id=account.id)
        return {"id": user.id, "slug": user.slug, "display_name": user.display_name, "is_active": user.is_active}
