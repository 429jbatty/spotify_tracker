"""Owner-only routes for the guided ListenBrainz connection."""

from math import ceil
from time import time

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from backend.app.clients.listenbrainz import ListenBrainzError
from backend.app.database.repositories.ingestion_source_repository import SourceConflict
from backend.app.dependencies import AppSession, AppSessions, DetachedOwnedProfile, OwnedProfile
from backend.app.schemas import ListenBrainzConnectRequest, ListenBrainzStatus, ListenBrainzSyncResponse
from backend.app.services.tracking import listenbrainz as polling
from backend.app.services.tracking import listenbrainz_connection as connections


class _ProofRoute(APIRoute):
    """Report request validation errors without echoing any supplied token."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_validation(request: Request):
            try:
                return await handle(request)
            except RequestValidationError:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Provide a ListenBrainz token as text.") from None

        return safe_validation


router = APIRouter(prefix="/users/{user_slug}/listenbrainz", tags=["listenbrainz"])


def _provider_error(error):
    status_code, detail = {
        "invalid_token": (400, "ListenBrainz did not accept the token."),
        "account_not_found": (409, "ListenBrainz could not find the connected account. Verify it again."),
        "rate_limited": (429, "ListenBrainz is rate limited. Try again after the cooldown."),
        "invalid_response": (502, "ListenBrainz returned an invalid response."),
        "provider_unavailable": (503, "ListenBrainz is temporarily unavailable."),
    }[error.code]
    headers = None if error.retry_at is None else {"Retry-After": str(max(0, ceil(error.retry_at - time())))}
    return HTTPException(status_code, detail, headers=headers)


def connect_listenbrainz(
    data: ListenBrainzConnectRequest, profile: DetachedOwnedProfile, sessions: AppSessions,
) -> ListenBrainzStatus:
    """Verify a token once and connect its public history."""
    try:
        return connections.connect_owned(profile, token=data.token, open_session=sessions)
    except ListenBrainzError as exc:
        raise _provider_error(exc) from None
    except SourceConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None


router.add_api_route("/connect", connect_listenbrainz, methods=["POST"],
                     response_model=ListenBrainzStatus, route_class_override=_ProofRoute)


@router.get("/status", response_model=ListenBrainzStatus)
def listenbrainz_status(session: AppSession, profile: OwnedProfile) -> ListenBrainzStatus:
    """Read the connection's latest acquisition facts."""
    return connections.status_owned(session, profile)


@router.post("/sync", response_model=ListenBrainzSyncResponse)
def sync_listenbrainz(profile: DetachedOwnedProfile, sessions: AppSessions) -> ListenBrainzSyncResponse:
    """Acquire a bounded prefix and run one shared resolution pass."""
    try:
        return polling.listenbrainz_poll(sessions).sync_owned(profile)
    except ListenBrainzError as exc:
        raise _provider_error(exc) from None
    except (SourceConflict, polling.ListenBrainzDisconnected) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except polling.ListenBrainzSyncFailed as exc:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc)) from None


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def disconnect_listenbrainz(profile: DetachedOwnedProfile, sessions: AppSessions) -> None:
    """Stop new acquisition and retain the profile's listening history."""
    connections.disconnect_owned(profile, open_session=sessions)
