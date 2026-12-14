"""Consume Google sign-in state before exchanging it for an application session."""

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from backend.app.database.repositories.product_events import record
from backend.app.clients import google_auth
from backend.app.config import Settings
from backend.app.database.engine import SessionFactory
from backend.app.database.repositories.account_repository import AccountRepository
from backend.app.database.transactions import begin_write

from .models import AuthRejected
from .sessions import stage_session, token_hash, utc_now

GOOGLE_STATE_TTL = timedelta(minutes=10)


def begin_google_sign_in(session: Session, *, settings: Settings, visitor_id: str | None = None) -> str:
    _require_configuration(settings)
    state = secrets.token_urlsafe(32)
    url = google_auth.authorization_url(settings, state)
    with session.begin():
        AccountRepository(session).stage_google_state(token_hash(state), utc_now(), visitor_id)
    return url


def cancel_google_sign_in(sessions: SessionFactory, *, state: str | None) -> None:
    if state:
        _take_state(sessions, state)


def complete_google_sign_in(
    sessions: SessionFactory, *, code: str, state: str, settings: Settings,
) -> tuple[int, str]:
    _require_configuration(settings)
    created_at, visitor_id = _take_state(sessions, state) or (None, None)
    if created_at is None or datetime.fromisoformat(created_at) + GOOGLE_STATE_TTL < datetime.now(timezone.utc):
        raise AuthRejected(
            "invalid_or_expired", "Google sign-in request is invalid or expired. Try again.",
        )

    try:
        identity = google_auth.exchange_identity(settings, code)
    except google_auth.GoogleSignInError as exc:
        raise AuthRejected(exc.reason, str(exc)) from None

    with sessions() as session, session.begin():
        begin_write(session)
        repository = AccountRepository(session)
        account = repository.find_by_subject(identity.subject)
        if account is None:
            account = repository.find_by_email(identity.email)
            if account is None:
                account = repository.create_account(
                    email=identity.email, google_subject=identity.subject, created_at=utc_now(),
                )
                record(session, "account_created", account_id=account.id, visitor_id=visitor_id)
            elif account.google_subject is not None:
                raise AuthRejected(
                    "identity_conflict", "This Google email belongs to a different account identity.",
                )
            else:
                repository.link_google_subject(account, identity.subject)
        account_id = account.id
        bearer = stage_session(repository, account_id=account_id)
    return account_id, bearer


def _take_state(sessions: SessionFactory, state: str) -> tuple[str, str | None] | None:
    with sessions() as session, session.begin():
        begin_write(session)
        return AccountRepository(session).take_google_state(token_hash(state))


def _require_configuration(settings: Settings) -> None:
    try:
        google_auth.require_configuration(settings)
    except google_auth.GoogleSignInError as exc:
        raise AuthRejected(exc.reason, str(exc)) from None
