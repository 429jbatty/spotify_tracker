"""ListenBrainz account verification, public history and optional recording lookup."""

from dataclasses import dataclass
from math import ceil
import os
from time import monotonic, sleep, time
from urllib.parse import quote
from uuid import UUID

import requests

from backend.app.clients.listenbrainz_rate import ListenBrainzRateLimited, request_slot, response_cooldown
from backend.app.clients.musicbrainz import MetadataUnavailable, USER_AGENT
from backend.app.observability import provider_call, record_provider_attempt, wait

# The upstream authenticated batch accepts up to 50 inputs of at most 250 characters each.
LOOKUP_LIMIT = 50
INPUT_LENGTH_LIMIT = 250
API_ROOT = "https://api.listenbrainz.org/1"
HISTORY_PAGE_LIMIT = 1_000
REQUEST_BUDGET_SECONDS = 8
LOOKUP_TIMEOUT_SECONDS = 12
TRANSIENT_SERVER_STATUSES = frozenset({500, 502, 503, 504})
_MATCH_TYPES = ("no_match", "low_quality", "med_quality", "high_quality", "exact_match")


class ListenBrainzError(Exception):
    """Transport-independent failure with an application-controlled code."""

    def __init__(self, code, *, retry_at=None, local_deferral=False):
        super().__init__(code)
        self.code = code
        self.retry_at = retry_at
        self.local_deferral = local_deferral


def _request_json(remote_operation, path, *, deadline=None, attempts=1, token=None, payload=None,
                  params=None, decode=None):
    read_timeout = LOOKUP_TIMEOUT_SECONDS if payload is not None else 4
    if deadline is None:
        deadline = monotonic() + max(REQUEST_BUDGET_SECONDS, read_timeout + 2)
    headers = {"User-Agent": USER_AGENT}
    if token is not None:
        headers["Authorization"] = f"Token {token}"
    with provider_call("listenbrainz", remote_operation, attempts_observable=True):
        for attempt in range(attempts):
            try:
                with request_slot(remote_operation, deadline) as defer_until:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise ListenBrainzError("provider_unavailable")
                    options = {
                        "headers": headers, "timeout": (min(2, remaining), min(read_timeout, remaining)),
                        "allow_redirects": False,
                    }
                    try:
                        if payload is None:
                            response = requests.get(f"{API_ROOT}/{path}", params=params, **options)
                        else:
                            response = requests.post(f"{API_ROOT}/{path}", json=payload, **options)
                    except requests.RequestException as exc:
                        record_provider_attempt("listenbrainz", remote_operation, timeout=isinstance(exc, requests.Timeout), failed=True)
                        raise ListenBrainzError("provider_unavailable") from None

                    status = response.status_code
                    record_provider_attempt("listenbrainz", remote_operation, status_code=status, failed=status != 200)
                    cooldown = response_cooldown(response.headers, status, time())
                    if cooldown is not None:
                        defer_until(cooldown)
                    if status == 429:
                        raise ListenBrainzError("rate_limited", retry_at=ceil(cooldown))
                if status == 200:
                    try:
                        body = response.json()
                    except ValueError:
                        raise ListenBrainzError("invalid_response") from None
                    return body if decode is None else decode(body)
                if status == 404 and remote_operation == "history":
                    raise ListenBrainzError("account_not_found")
                if status == 401 and remote_operation == "validate_token":
                    raise ListenBrainzError("invalid_token")
                code = "provider_unavailable" if status in TRANSIENT_SERVER_STATUSES else "invalid_response"
                raise ListenBrainzError(code)
            except ListenBrainzRateLimited as exc:
                # A refused retry follows a failed request. Only a first-slot
                # deferral is safe to treat as a bounded, unattempted page.
                raise ListenBrainzError("rate_limited", retry_at=exc.retry_at, local_deferral=attempt == 0) from None
            except OSError:
                raise ListenBrainzError("provider_unavailable") from None
            except ListenBrainzError as exc:
                if exc.code != "provider_unavailable" or attempt + 1 == attempts or monotonic() + 1 >= deadline:
                    raise
                with wait("listenbrainz", remote_operation, "retry"):
                    sleep(0.25)


def validate_token(token):
    """Return the verified public username after one proof request."""
    token = token.strip()
    if not token or len(token) > 512 or any(not 33 <= ord(character) <= 126 for character in token):
        raise ListenBrainzError("invalid_token")
    response = _request_json("validate_token", "validate-token", token=token)
    if isinstance(response, dict) and response.get("valid") is False:
        raise ListenBrainzError("invalid_token")
    username = response.get("user_name") if isinstance(response, dict) and response.get("valid") is True else None
    if (not isinstance(username, str) or not username.strip() or len(username) > 255
            or not username.isprintable()
            or any(part in {"", ".", ".."} for part in username.split("/"))):
        raise ListenBrainzError("invalid_response")
    return username


def fetch_history(username, *, min_ts, deadline):
    """Read one bounded forward page by verified username without authorization."""
    response = _request_json(
        "history", f"user/{quote(username, safe='')}/listens",
        params={"min_ts": min_ts, "count": HISTORY_PAGE_LIMIT}, deadline=deadline, attempts=2,
    )
    payload = response.get("payload") if isinstance(response, dict) else None
    rows = payload.get("listens") if isinstance(payload, dict) else None
    if (not isinstance(rows, list) or len(rows) > HISTORY_PAGE_LIMIT or payload.get("user_id") != username
            or type(payload.get("count")) is not int or payload["count"] != len(rows)
            or payload.get("playing_now")):
        raise ListenBrainzError("invalid_response")
    return rows


@dataclass(frozen=True)
class RecordingQuery:
    """Only the submitted public music text needed by the lookup service."""

    artist: str
    title: str
    release: str | None

    def payload(self):
        """Use the endpoint field names and omit absent album text."""
        fields = {"artist_name": self.artist, "recording_name": self.title}
        if self.release is not None:
            fields["release_name"] = self.release
        return fields


def _associated(rows, queries):
    """Validate all indices and echoed inputs before accepting any batch result.

    Args:
        rows: Provider response rows to validate before accepting any result.
        queries: Public recording-query inputs in exact request order.
    """
    if not isinstance(rows, list) or len(rows) != len(queries):
        raise MetadataUnavailable("Incomplete ListenBrainz response")
    associated = {}
    for row in rows:
        index = row.get("index") if isinstance(row, dict) else None
        if type(index) is not int or not 0 <= index < len(queries) or index in associated:
            raise MetadataUnavailable("Invalid ListenBrainz result index")
        query = queries[index]
        if (row.get("artist_name_arg"), row.get("recording_name_arg"), row.get("release_name_arg")) != (
            query.artist, query.title, query.release,
        ):
            raise MetadataUnavailable("Mismatched ListenBrainz result")
        associated[index] = row
    return [associated[index] for index in range(len(queries))]


def lookup_recordings(queries):
    """Fetch positive recording mappings from ListenBrainz, if configured.

    Args:
        queries: Ordered, distinct RecordingQuery inputs, capped by LOOKUP_LIMIT.

    Returns:
        Dictionary keyed by its original query with a response row and match type.
        Empty results are inconclusive because the pinned batch fuzzy stage is disabled.

    Raises:
        MetadataUnavailable: Transport, authentication, or response association failed.
    """
    token = os.environ.get("ALBUMARY_LISTENBRAINZ_LOOKUP_TOKEN")
    if not token or not queries:
        return {}
    if len(queries) > LOOKUP_LIMIT or any(sum(map(len, query.payload().values())) > INPUT_LENGTH_LIMIT for query in queries):
        raise ValueError("ListenBrainz batch exceeds API limits")
    try:
        rows = _request_json(
            "recording_lookup", "metadata/lookup/", token=token,
            payload={"recordings": [query.payload() for query in queries]},
            decode=lambda result: _associated(result, queries),
        )
    except ListenBrainzError:
        raise MetadataUnavailable("ListenBrainz lookup unavailable") from None
    matches = {}
    for query, row in zip(queries, rows, strict=True):
        recording = row.get("recording_mbid")
        if recording is None:
            continue
        try:
            if not isinstance(recording, str) or str(UUID(recording)) != recording:
                raise ValueError
        except ValueError:
            raise MetadataUnavailable("Malformed ListenBrainz recording identifier") from None
        for field in ("recording_name", "artist_credit_name"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise MetadataUnavailable("Incomplete ListenBrainz recording identity")
        # Exact phases have no match_type field. The fuzzy phase (when enabled)
        # returns the same numeric rule labels as the pinned internal matcher.
        match_type = row.get("match_type", 4)
        if type(match_type) is not int or not 1 <= match_type < len(_MATCH_TYPES):
            raise MetadataUnavailable("Invalid ListenBrainz match type")
        matches[query] = (row, _MATCH_TYPES[match_type])
    return matches
