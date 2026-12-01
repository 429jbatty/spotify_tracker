"""MusicBrainz and Cover Art Archive requests, pacing, and retries."""

import socket
import threading
import time

import musicbrainzngs
import structlog

musicbrainzngs.set_useragent(
    "AlbumTracker",
    "1.0",
    "your_email@example.com",
)


RATE_LIMIT = 1.1
MAX_RETRIES = 5
RETRY_DELAY = 3
REQUEST_TIMEOUT_SECONDS = 20

# This SDK uses the default socket timeout and can retry inside one wrapper attempt.
socket.setdefaulttimeout(REQUEST_TIMEOUT_SECONDS)
NetworkError = musicbrainzngs.NetworkError

logger = structlog.get_logger(__name__)

_rate_lock = threading.Lock()
_last_request_time: float | None = None


def _rate_limited_request():
    global _last_request_time

    with _rate_lock:
        if _last_request_time is not None:
            remaining = RATE_LIMIT - (time.monotonic() - _last_request_time)
            if remaining > 0:
                time.sleep(remaining)
        _last_request_time = time.monotonic()


def _with_retries(func, *args, spotify_url_lookup: bool = False, **kwargs):
    for attempt in range(MAX_RETRIES):
        try:
            _rate_limited_request()
            return func(*args, **kwargs)
        except NetworkError:
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
            if spotify_url_lookup:
                logger.warning(
                    "musicbrainz_lookup_fallback", reason="network_error",
                    attempts=MAX_RETRIES, operation="spotify_url_search",
                )
                return {}
            logger.warning(
                "musicbrainz_request_failed", reason="network_error", attempts=MAX_RETRIES,
                operation=getattr(func, "__name__", "unknown"),
            )
            raise


def search_release_groups(artist: str, album: str, limit: int = 25):
    result = _with_retries(
        musicbrainzngs.search_release_groups,
        releasegroup=album,
        artist=artist,
        limit=limit,
    )
    return result.get("release-group-list", [])


def _escape_lucene_phrase(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace('"', '\\"')


def search_release_groups_by_title(artist: str, album: str, limit: int = 25):
    query = f'artist:"{_escape_lucene_phrase(artist)}" AND {_escape_lucene_phrase(album)}'
    result = _with_retries(musicbrainzngs.search_release_groups, query=query, limit=limit)
    return result.get("release-group-list", [])


def get_release_group_by_id(release_group_mbid: str):
    result = _with_retries(
        musicbrainzngs.get_release_group_by_id,
        release_group_mbid,
        includes=["artist-credits", "aliases", "tags", "url-rels"],
    )
    return result.get("release-group")


def get_releases_for_group(release_group_mbid: str):
    result = _with_retries(
        musicbrainzngs.browse_releases,
        release_group=release_group_mbid,
        includes=["artist-credits", "labels", "media"],
        release_status=["official"],
        limit=100,
    )
    return result.get("release-list", [])


def get_release_by_id(release_id: str):
    result = _with_retries(
        musicbrainzngs.get_release_by_id,
        release_id,
        includes=[
            "recordings",  # tracklist info
            "labels",  # label info
            "tags",  # genre/tags
            "artist-credits",  # main artist(s)
            "artist-rels",  # relationships for artist (optional, useful for credits)
            "release-rels",  # release-level relationships (e.g., production, mastering)
            "release-group-rels",
            "work-rels",  # track-level relationships (composer, producer, etc.)
            "work-level-rels",
            "url-rels",  # Wikipedia, Discogs links
            "recording-level-rels",
        ],
    )
    return result.get("release")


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


def search_release_by_spotify_url(spotify_url: str):
    """Find a release by Spotify URL. A failed search falls back to title lookup."""
    result = _with_retries(
        musicbrainzngs.search_releases, query=f'url:"{spotify_url}"', limit=1, spotify_url_lookup=True,
    )
    releases = result.get("release-list", [])
    return releases[0] if releases else None
