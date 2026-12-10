"""Optional ListenBrainz recording lookup using its documented batch API."""

from dataclasses import dataclass
import os
from uuid import UUID

import requests

from backend.app.clients.musicbrainz import MetadataUnavailable, USER_AGENT
from backend.app.observability import provider_call, record_provider_attempt

# The upstream authenticated batch accepts up to 50 inputs of at most 250 characters each.
LOOKUP_LIMIT = 50
INPUT_LENGTH_LIMIT = 250
REQUEST_TIMEOUT = 12
_MATCH_TYPES = ("no_match", "low_quality", "med_quality", "high_quality", "exact_match")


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
    with provider_call("listenbrainz", "recording_lookup", attempts_observable=True):
        response_received = False
        try:
            response = requests.post(
                "https://api.listenbrainz.org/1/metadata/lookup/",
                json={"recordings": [query.payload() for query in queries]},
                headers={"Authorization": f"Token {token}", "User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT, allow_redirects=False,
            )
            response_received = True
            status = response.status_code if type(response.status_code) is int else None
            record_provider_attempt("listenbrainz", "recording_lookup", status_code=status, failed=status is not None and status >= 400)
            response.raise_for_status()
            rows = _associated(response.json(), queries)
        except (requests.RequestException, ValueError) as exc:
            if isinstance(exc, requests.RequestException) and not response_received:
                record_provider_attempt("listenbrainz", "recording_lookup", timeout=isinstance(exc, requests.Timeout), failed=True)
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
