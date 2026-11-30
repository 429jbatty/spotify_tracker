"""Create Google-linked accounts for tests that do not exercise the callback."""

from datetime import datetime, timezone

from backend.app.database.repositories.account_repository import AccountRepository


def create_google_account(session, *, email, google_subject=None, created_at=None):
    normalized_email = email.strip().casefold()
    return AccountRepository(session).create_account(
        email=normalized_email,
        google_subject=google_subject or f"fixture:{normalized_email}",
        created_at=created_at or datetime.now(timezone.utc).isoformat(),
    )
