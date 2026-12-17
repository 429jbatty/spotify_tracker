"""Fetch paginated native Last.fm reports with bounded provider retries."""

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
import structlog

from backend.app.observability import wait, record_provider_attempt
from backend.app.observability.measurements import remote



logger = structlog.get_logger(__name__)

LASTFM_FETCH_RETRIES = 3
LASTFM_RETRY_SECONDS = 1.0


@dataclass
class LastfmFetchResult:
    """Fetched native rows and the provider-reported range size."""

    rows: list[Any]
    total_available: int | None
    reported_total: int | None = None


def fetch_lastfm_recent_tracks(
    username: str,
    api_key: str,
    last_imported_at: str | None,
    *,
    max_pages: int | None = None,
    max_rows: int | None = None,
) -> LastfmFetchResult:
    """Read a finite range, optionally capped for the read-only preview.

    Args:
        username: Provider account to fetch.
        api_key: Server credential for the Last.fm API.
        last_imported_at: Trusted boundary timestamp, overlapped on the next request.
        max_pages: Optional preview page limit.
        max_rows: Optional preview row limit.
    """
    rows: list[Any] = []
    page = 1
    total_pages = 1
    total_available: int | None = None
    reported_total: int | None = None
    from_timestamp = _lastfm_from_timestamp(last_imported_at)

    with httpx.Client(timeout=20.0) as client:
        while page <= total_pages:
            if max_pages is not None and page > max_pages:
                break
            if max_rows is not None and len(rows) >= max_rows:
                break

            payload = _fetch_lastfm_page(
                client=client,
                username=username,
                api_key=api_key,
                page=page,
                from_timestamp=from_timestamp,
            )
            recent_tracks = payload.get("recenttracks")
            if not isinstance(recent_tracks, dict):
                raise ValueError("Last.fm returned an invalid recent-track page.")
            track_rows = recent_tracks.get("track", [])
            attr = recent_tracks.get("@attr", {})
            total_pages = int(attr.get("totalPages") or 1)
            if not isinstance(track_rows, list):
                raise ValueError("Last.fm returned invalid recent-track data.")
            if total_available is None:
                total_available = _lastfm_total_available(attr, track_rows)
                reported_total = _parse_count(attr.get("total"))
            if max_rows is not None:
                track_rows = track_rows[:max_rows - len(rows)]
            rows.extend(track_rows)
            page += 1

    return LastfmFetchResult(rows=rows, total_available=total_available, reported_total=reported_total)


@remote("lastfm", "recent_tracks_page", attempts_observable=True)
def _fetch_lastfm_page(
    *,
    client: httpx.Client,
    username: str,
    api_key: str,
    page: int,
    from_timestamp: int | None,
) -> dict[str, Any]:
    """Request a page without persisting partial acquisition.

    Args:
        client: HTTP client scoped to the whole finite acquisition.
        username: Last.fm provider account.
        api_key: Protected server API credential.
        page: One-based requested page.
        from_timestamp: Exclusive lower bound in UTC seconds.
    """
    params = {
        "method": "user.getRecentTracks",
        "user": username,
        "api_key": api_key,
        "format": "json",
        "limit": 200,
        "page": page,
        **({"from": from_timestamp} if from_timestamp else {}),
    }
    last_error: Exception | None = None

    for attempt in range(1, LASTFM_FETCH_RETRIES + 1):
        try:
            response = client.get("https://ws.audioscrobbler.com/2.0/", params=params)
            record_provider_attempt("lastfm", "recent_tracks_page", status_code=response.status_code, failed=response.status_code >= 400)
            response.raise_for_status()
            payload = response.json()
            _raise_for_lastfm_error_payload(payload, page)
            return payload
        except httpx.HTTPStatusError as exc:
            last_error = exc
            status_code = exc.response.status_code
            if status_code < 500 and status_code != 429:
                break
        except httpx.HTTPError as exc:
            record_provider_attempt("lastfm", "recent_tracks_page", timeout=isinstance(exc, httpx.TimeoutException), failed=True)
            last_error = exc

        if attempt < LASTFM_FETCH_RETRIES:
            with wait("lastfm", "recent_tracks_page", "retry"):
                time.sleep(LASTFM_RETRY_SECONDS)

    if isinstance(last_error, httpx.HTTPStatusError):
        status_code = last_error.response.status_code
        logger.warning("lastfm_request_failed", reason="rate_limited" if status_code == 429 else "http_error", status_code=status_code, attempts=attempt, page=page)
        raise ValueError(
            f"Last.fm failed while fetching page {page} with HTTP {status_code}. "
            "No import rows were saved. Try again later."
        ) from None

    logger.warning("lastfm_request_failed", reason="timeout" if isinstance(last_error, httpx.TimeoutException) else "network_error", attempts=attempt, page=page)
    raise ValueError(
        f"Last.fm failed while fetching page {page}. No import rows were saved. Try again later."
    ) from None


def _raise_for_lastfm_error_payload(payload: dict[str, Any], page: int) -> None:
    if "error" not in payload:
        return

    raise ValueError(
        f"Last.fm rejected the request for page {page}. "
        "No import rows were saved."
    )


def _parse_count(value):
    """Parse one provider count, returning None for malformed values.

    Args:
        value: Native Last.fm page metadata value.
    """
    if type(value) not in (int, str):
        return None
    try:
        count = int(value)
    except ValueError:
        return None
    return count if count >= 0 else None


def _lastfm_total_available(attr: dict[str, Any], track_rows: list[dict[str, Any]]) -> int:
    total = _parse_count(attr.get("total"))
    if total is not None:
        return total

    total_pages = _parse_count(attr.get("totalPages")) or 1
    per_page = _parse_count(attr.get("perPage")) or 200
    if total_pages <= 1:
        return len(track_rows)
    return total_pages * per_page


def _lastfm_from_timestamp(listened_at: str | None) -> int | None:
    """Choose an API lower bound that includes the committed boundary second.

    Args:
        listened_at: Last trusted acquisition boundary as an aware ISO timestamp.
    """
    if not listened_at:
        return None
    try:
        parsed = datetime.fromisoformat(listened_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    # Last.fm documents "from" as exclusive; subtract one whole source second.
    return int(parsed.timestamp()) - 1
