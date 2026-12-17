"""MusicBrainz and Cover Art Archive requests, pacing, and retries."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import socket
import time
from uuid import UUID

import musicbrainzngs
import requests
import structlog

from backend.app.clients import musicbrainz_rate
from backend.app.observability import provider_call, wait, record_provider_attempt, record
from backend.app.observability.measurements import remote

CONTACT_URL = "https://github.com/429jbatty/spotify_tracker"
musicbrainzngs.set_useragent("AlbumTracker", "1.0", CONTACT_URL)


MAX_RETRIES = 5
RETRY_DELAY = 3
REQUEST_TIMEOUT_SECONDS = 20
USER_AGENT = f"AlbumTracker/1.0 ({CONTACT_URL})"

# This SDK uses the default socket timeout and can retry inside one wrapper attempt.
socket.setdefaulttimeout(REQUEST_TIMEOUT_SECONDS)
NetworkError = musicbrainzngs.NetworkError

logger = structlog.get_logger(__name__)


@contextmanager
def _rate_limited_request(provider="musicbrainz", operation="entity_lookup"):
    with ExitStack() as stack:
        try:
            defer = stack.enter_context(musicbrainz_rate.request_slot(provider, operation))
        except (OSError, ValueError) as exc:
            raise ProviderOutage("MusicBrainz pacing unavailable") from exc
        yield defer


@remote("cover_art_archive", "image_list")
def _with_retries(func, *args, **kwargs):
    """Retry Cover Art Archive SDK requests after transient network failures.

    Args:
        func: SDK operation to invoke after pacing the request.
        args: Positional arguments passed to the operation.
        kwargs: Keyword arguments passed to the operation.

    Returns:
        The successful SDK response.

    Raises:
        NetworkError: All bounded attempts failed.
    """
    for attempt in range(MAX_RETRIES):
        try:
            with _rate_limited_request("cover_art_archive", "image_list"):
                record("provider", {"remote_provider": "cover_art_archive", "remote_operation": "image_list", "attempts_observable": False}, sdk_wrapper_attempt_count=1)
                return func(*args, **kwargs)
        except NetworkError:
            if attempt < MAX_RETRIES - 1:
                with wait("cover_art_archive", "image_list", "retry"):
                    time.sleep(RETRY_DELAY)
                continue
            logger.warning(
                "musicbrainz_request_failed", reason="network_error", attempts=MAX_RETRIES,
                operation=getattr(func, "__name__", "unknown"),
            )
            raise


def _escape_lucene_phrase(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace('"', '\\"')


def _https_url(url: str | None):
    if not url:
        return None
    return url.replace("http://", "https://", 1)


def _front_cover_url_from_images(cover_art: dict):
    images = cover_art.get("images", [])
    front_images = [img for img in images if img.get("front")]
    approved_front_images = [img for img in front_images if img.get("approved")]
    candidates = approved_front_images or front_images or images

    if not candidates:
        return None

    image = candidates[0]
    thumbnails = image.get("thumbnails", {})
    return _https_url(
        thumbnails.get("1200")
        or thumbnails.get("500")
        or thumbnails.get("large")
        or image.get("image")
    )


def _cover_art_url(fetch_images, mbid: str):
    try:
        cover_art = _with_retries(fetch_images, mbid)
    except musicbrainzngs.ResponseError:
        return None
    return _front_cover_url_from_images(cover_art)


def get_cover_art_url(release_mbid: str | None, release_group_mbid: str | None = None):
    if release_mbid:
        release_image = _cover_art_url(musicbrainzngs.get_image_list, release_mbid)
        if release_image:
            return release_image
    if release_group_mbid:
        return _cover_art_url(musicbrainzngs.get_release_group_image_list, release_group_mbid)
    return None


class MetadataUnavailable(RuntimeError):
    """An unavailable or malformed provider response cannot establish a miss."""


class ProviderOutage(MetadataUnavailable):
    """A transport failure, rate limit or server outage affects the whole pass."""


class TemporaryThrottle(ProviderOutage):
    """A 503 whose shared backoff fits within the next request slot."""


class InconsistentPage(MetadataUnavailable):
    """A paginated response no longer agrees with its offset and count."""


@dataclass(frozen=True)
class Page:
    """A bounded provider response with its completeness made explicit."""

    items: tuple[dict, ...]
    complete: bool
    total: int | None = None


# Listening work retries durably. One request per budget slot avoids the SDK's
# internal eight-attempt retries holding up an entire scheduled pass.
LISTENING_TIMEOUT_SECONDS = 8


def _listening_request(entity, *, mbid=None, **params):
    """Measure code-defined endpoint operations without logging IDs or queries."""
    remote_operation = {
        "release-group": "album_group" if mbid else "find_album_groups",
        "release": "album_release" if mbid else "album_releases",
        "recording": "find_recordings",
        "url": "spotify_album_links",
    }.get(entity, "entity_lookup")
    with provider_call("musicbrainz", remote_operation, attempts_observable=True):
        return _perform_listening_request(entity, mbid=mbid, remote_operation=remote_operation, **params)


def _transport_failure_kind(exc):
    # Timeout, proxy and TLS errors can also be connection errors.
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if isinstance(exc, requests.exceptions.SSLError):
        return "tls"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(exc, requests.ConnectionError):
        return "connection"
    return "transport"


def _perform_listening_request(entity, *, mbid=None, remote_operation="entity_lookup", **params):
    """Read one paced MusicBrainz response using the existing XML parser.

    Args:
        entity: MusicBrainz entity namespace used in the response envelope.
        mbid: Optional canonical MusicBrainz entity identifier.
        params: Provider query parameters, including requested relationships or format.
    """
    path = f"{entity}/{mbid}" if mbid else entity
    response_received = False
    try:
        with _rate_limited_request("musicbrainz", remote_operation) as defer:
            response = requests.get(
                f"https://musicbrainz.org/ws/2/{path}", params=params,
                headers={"User-Agent": USER_AGENT}, timeout=LISTENING_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
            response_received = True
            retry_after = response.headers.get("Retry-After")
            temporary_throttle = False
            if response.status_code in (429, 503):
                now = time.time()
                if response.status_code == 503:
                    deadline = now + 3
                    if retry_after is not None:
                        deadline = max(deadline, musicbrainz_rate.retry_after(retry_after, now))
                    temporary_throttle = deadline <= now + musicbrainz_rate.MAX_WAIT_SECONDS
                else:
                    deadline = musicbrainz_rate.retry_after(retry_after, now)
                defer(deadline)
        record_provider_attempt("musicbrainz", remote_operation, status_code=response.status_code, failed=response.status_code not in (200, 404))
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            record("provider_failure", {"remote_provider": "musicbrainz", "remote_operation": remote_operation,
                                        "failure_kind": "http", "status_code": response.status_code,
                                        "retry_after_present": retry_after is not None}, failure_count=1)
            if temporary_throttle:
                raise TemporaryThrottle("MusicBrainz temporarily unavailable")
            if response.status_code == 429 or response.status_code >= 500:
                raise ProviderOutage("MusicBrainz temporarily unavailable")
            raise MetadataUnavailable("MusicBrainz request failed")
        if params.get("fmt") == "json":
            return response.json()
        return musicbrainzngs.mb_parser_xml(response.content)
    except (requests.RequestException, musicbrainzngs.MusicBrainzError, ValueError) as exc:
        if isinstance(exc, requests.RequestException) and not response_received:
            record_provider_attempt("musicbrainz", remote_operation, timeout=isinstance(exc, requests.Timeout), failed=True)
            record("provider_failure", {"remote_provider": "musicbrainz", "remote_operation": remote_operation,
                                        "failure_kind": _transport_failure_kind(exc)}, failure_count=1)
            raise ProviderOutage("MusicBrainz response unavailable") from None
        raise MetadataUnavailable("MusicBrainz response unavailable") from None


def _music_entity_id(value):
    return isinstance(value, str) and str(UUID(value)) == value


def _identified_row(row, entity):
    """Reject search rows lacking usable identity, title or artist credits.

    Args:
        row: Provider or persisted record being projected.
        entity: MusicBrainz entity namespace used in the response envelope.
    """
    try:
        if (not isinstance(row, dict) or not _music_entity_id(row.get("id"))
                or not isinstance(row.get("title"), str) or not row["title"].strip()):
            return False
    except ValueError:
        return False
    if entity == "release":
        return True
    phrase = row.get("artist-credit-phrase")
    if isinstance(phrase, str) and phrase.strip():
        return True
    return any(isinstance(credit, dict) and (credit.get("name") or (credit.get("artist") or {}).get("name"))
               for credit in row.get("artist-credit") or [])


def _page(result, entity, limit, offset=0):
    """Require the MusicBrainz count and list to agree before counting a miss.

    Args:
        result: Parsed MusicBrainz envelope with a list and authoritative total count.
        entity: MusicBrainz entity namespace used in the response envelope.
        limit: Maximum number of results accepted for this bounded request.
        offset: Number of summaries already consumed in this browse.
    """
    if not isinstance(result, dict):
        raise MetadataUnavailable("Missing MusicBrainz search response")
    count = result.get(f"{entity}-count")
    rows = result.get(f"{entity}-list", [] if count == 0 else None)
    if type(count) is not int or not isinstance(rows, list) or any(not _identified_row(row, entity) for row in rows):
        raise MetadataUnavailable("Malformed MusicBrainz search response")
    if offset + len(rows) > count or len(rows) > limit:
        raise InconsistentPage("Inconsistent MusicBrainz search count")
    return Page(tuple(rows), count == offset + len(rows), count)


def find_album_groups(artist, title, *, broad=False, limit=25):
    """Search using Albumary's fielded and broadened title forms.

    Args:
        artist: Optional artist text for exact, unambiguous operator selection.
        title: Submitted album title used for bounded public candidate selection.
        broad: Use the broader title phrase query after a fielded search misses.
        limit: Maximum number of results accepted for this bounded request.
    """
    phrase = _escape_lucene_phrase(title)
    title_query = f'"{phrase}"' if broad else f'releasegroup:"{phrase}"'
    artist_query = f' AND artist:"{_escape_lucene_phrase(artist)}"' if artist else ""
    return _page(_listening_request("release-group", query=title_query + artist_query, limit=limit),
                 "release-group", limit)


def find_recordings(artist, title, *, limit=25):
    """Return a bounded recording search for exact local validation.

    Args:
        artist: Optional artist text for exact, unambiguous operator selection.
        title: Submitted album title used for bounded public candidate selection.
        limit: Maximum number of results accepted for this bounded request.
    """
    query = f'recording:"{_escape_lucene_phrase(title)}" AND artist:"{_escape_lucene_phrase(artist)}"'
    return _page(_listening_request("recording", query=query, limit=limit), "recording", limit)


def album_group(mbid):
    """Look up one release group; None means a verified 404.

    Args:
        mbid: Optional canonical MusicBrainz entity identifier.
    """
    result = _listening_request("release-group", mbid=mbid, inc="artist-credits+aliases+tags+url-rels")
    return _entity(result, "release-group", mbid)


def album_releases(mbid, *, limit=100, offset=0):
    """Browse official release summaries within one verified group.

    Args:
        mbid: Optional canonical MusicBrainz entity identifier.
        limit: Maximum number of results accepted for this bounded request.
        offset: Number of summaries already consumed in this browse.
    """
    result = _listening_request("release", **{"release-group": mbid}, inc="artist-credits+media",
                                status="official", limit=limit, **({"offset": offset} if offset else {}))
    return _page(result, "release", limit, offset)


def album_release(mbid):
    """Fetch MusicBrainz media, recordings and actual release-group membership.

    Args:
        mbid: Optional canonical MusicBrainz entity identifier.
    """
    result = _listening_request(
        "release", mbid=mbid,
        inc="release-groups+recordings+labels+artist-credits+artist-rels+work-rels+work-level-rels+recording-level-rels+url-rels",
    )
    return _entity(result, "release", mbid)


def _entity(result, kind, expected_mbid):
    if result is None:
        return None
    row = result.get(kind) if isinstance(result, dict) else None
    if not isinstance(row, dict) or row.get("id") != expected_mbid:
        raise MetadataUnavailable("MusicBrainz entity does not match lookup")
    return row


def spotify_album_links(spotify_url, *, limit=8):
    """Read exact URL relationships to releases and groups, with a bounded result.

    Args:
        spotify_url: Optional Spotify album URL to verify within the same release group.
        limit: Maximum number of results accepted for this bounded request.
    """
    payload = _listening_request("url", resource=spotify_url, inc="release-rels+release-group-rels", fmt="json")
    if payload is None:
        return Page((), True)
    if (not isinstance(payload, dict) or payload.get("resource") != spotify_url
            or not isinstance(payload.get("relations"), list)
            or any(not isinstance(row, dict) for row in payload["relations"])):
        raise MetadataUnavailable("MusicBrainz URL relationship response mismatched")
    links = [row for row in payload["relations"] if row.get("target-type") in {"release", "release_group", "release-group"}]
    return Page(tuple(links[:limit]), len(links) <= limit)
