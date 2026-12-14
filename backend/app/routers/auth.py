from urllib.parse import urlencode
from uuid import UUID

import structlog

from fastapi import APIRouter, Header, Query, Response, status
from fastapi.responses import RedirectResponse

from backend.app.config import get_settings
from backend.app.dependencies import AppSession, AppSessions, AuthenticatedAccount as AppAccount, BearerAuthorization
from backend.app.schemas import AuthenticatedAccount, GoogleAuthorizeResponse
from backend.app.services.auth import entrypoints as auth_operations

router = APIRouter(prefix="/auth", tags=["auth"])
logger = structlog.get_logger(__name__)


@router.get("/google/start", response_model=GoogleAuthorizeResponse)
def start_google_sign_in(session: AppSession, x_visitor_id: UUID | None = Header(None)) -> GoogleAuthorizeResponse:
    url = auth_operations.begin_google_sign_in(
        session, settings=get_settings(), visitor_id=str(x_visitor_id) if x_visitor_id else None,
    )
    return GoogleAuthorizeResponse(authorize_url=url)


@router.get("/me", response_model=AuthenticatedAccount)
def current_account(session: AppSession, account: AppAccount) -> AuthenticatedAccount:
    return AuthenticatedAccount(**auth_operations.account_payload(session, account))


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(session: AppSession, authorization: BearerAuthorization = None) -> Response:
    auth_operations.revoke_session(session, authorization=authorization)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/google/callback")
def google_callback(
    sessions: AppSessions,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    settings = get_settings()
    if error:
        auth_operations.cancel_google_sign_in(sessions, state=state)
        logger.info("sign_in_failed", provider="google", reason="cancelled")
        return _frontend_auth_error_redirect(settings.frontend_origin, "cancelled")
    if not code or not state:
        logger.warning("sign_in_failed", provider="google", reason="invalid_request")
        return _frontend_auth_error_redirect(settings.frontend_origin, "invalid_request")
    try:
        account_id, session_token = auth_operations.complete_google_sign_in(
            sessions, code=code, state=state, settings=settings,
        )
    except auth_operations.AuthRejected as exc:
        logger.warning("sign_in_failed", provider="google", reason=exc.reason)
        return _frontend_auth_error_redirect(settings.frontend_origin, exc.reason)
    logger.info("sign_in_succeeded", provider="google", account_id=account_id)
    fragment = urlencode({"session_token": session_token})
    return RedirectResponse(url=f"{settings.frontend_origin.rstrip('/')}/auth/callback#{fragment}", status_code=status.HTTP_303_SEE_OTHER)


def _frontend_auth_error_redirect(frontend_origin: str, error_code: str) -> RedirectResponse:
    query = urlencode({"auth_error": error_code})
    return RedirectResponse(
        url=f"{frontend_origin.rstrip('/')}/auth/callback?{query}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
