"""Issue and authenticate opaque application bearer sessions."""

import hashlib
import secrets
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from backend.app.database.repositories.account_repository import AccountRepository

from .models import AccountIdentity, AuthRejected


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def stage_session(repository: AccountRepository, *, account_id: int) -> str:
    token = secrets.token_urlsafe(32)
    repository.record_session(account_id=account_id, token_hash=token_hash(token), created_at=utc_now())
    return token


def require_account(session: Session, *, authorization: str | None) -> AccountIdentity:
    token = bearer_token(authorization)
    if token is None:
        raise AuthRejected("authentication_required", "Sign in to continue.")
    account = AccountRepository(session).account_for_token(token_hash(token))
    if account is None:
        raise AuthRejected("invalid_session", "Your session is invalid or has expired. Sign in again.")
    return AccountIdentity(*account)


def bearer_token(authorization: str | None) -> str | None:
    scheme, _, token = (authorization or "").partition(" ")
    return token if scheme.casefold() == "bearer" and token else None
