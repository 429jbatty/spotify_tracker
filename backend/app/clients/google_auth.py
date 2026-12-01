"""Exchange Google's authorization code and return a verified account identity."""

from dataclasses import dataclass
from functools import partial
from urllib.parse import urlencode

import httpx
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token

from backend.app.authorization import normalize_account_email
from backend.app.config import Settings

GOOGLE_AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_REQUEST_TIMEOUT = 10


@dataclass(frozen=True, slots=True)
class GoogleIdentity:
    subject: str
    email: str


class GoogleSignInError(Exception):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def require_configuration(settings: Settings) -> None:
    if not all((settings.google_client_id, settings.google_client_secret, settings.google_redirect_uri)):
        raise GoogleSignInError("unavailable", "Google sign-in is not configured yet.")


def authorization_url(settings: Settings, state: str) -> str:
    query = urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    return f"{GOOGLE_AUTHORIZATION_ENDPOINT}?{query}"


def exchange_identity(settings: Settings, code: str) -> GoogleIdentity:
    try:
        response = httpx.post(
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "code": code,
                "client_id": settings.google_client_id,
                "client_secret": settings.google_client_secret,
                "redirect_uri": settings.google_redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=GOOGLE_REQUEST_TIMEOUT,
        )
    except httpx.HTTPError:
        raise GoogleSignInError(
            "unavailable", "Google sign-in is temporarily unavailable. Try again.",
        ) from None
    if response.is_error:
        raise GoogleSignInError(
            "invalid_or_expired", "Google could not complete sign-in. Try again.",
        )

    try:
        payload = response.json()
        token = payload.get("id_token") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise ValueError()
        fetch_certificates = partial(GoogleRequest(), timeout=GOOGLE_REQUEST_TIMEOUT)
        claims = id_token.verify_oauth2_token(token, fetch_certificates, settings.google_client_id)
    except Exception:
        # The verifier can fail because of invalid claims or certificate transport.
        raise GoogleSignInError(
            "invalid_or_expired", "Google returned an invalid identity token.",
        ) from None

    try:
        subject = claims.get("sub")
        email = claims.get("email")
        if (
            not isinstance(subject, str) or not subject.strip()
            or not isinstance(email, str) or claims.get("email_verified") is not True
        ):
            raise ValueError()
        return GoogleIdentity(subject, normalize_account_email(email))
    except (AttributeError, ValueError):
        raise GoogleSignInError(
            "invalid_or_expired", "Google did not return a verified account identity.",
        ) from None
