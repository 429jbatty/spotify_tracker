"""Read Spotify recent plays and album facts with a user's access token."""

from datetime import timezone

from dateutil.parser import isoparse
from spotipy import Spotify
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyOAuth
import structlog

from backend.app.config import get_settings


RECENT_PLAY_LIMIT = 50
RECENT_PLAY_SCOPE = "user-read-recently-played"
logger = structlog.get_logger(__name__)


def create_spotify_oauth(*, show_dialog: bool = False) -> SpotifyOAuth:
    """Build a Spotify OAuth client with a fresh in-memory token cache."""
    settings = get_settings()
    for name, value in (
        ("SPOTIFY_CLIENT_ID", settings.spotify_client_id),
        ("SPOTIFY_CLIENT_SECRET", settings.spotify_client_secret),
        ("SPOTIFY_REDIRECT_URI", settings.spotify_redirect_uri),
    ):
        if not value:
            raise LookupError(f"{name} is not configured.")
    return SpotifyOAuth(
        client_id=settings.spotify_client_id,
        client_secret=settings.spotify_client_secret,
        redirect_uri=settings.spotify_redirect_uri,
        scope=RECENT_PLAY_SCOPE,
        show_dialog=show_dialog,
        cache_handler=MemoryCacheHandler(),
    )


def create_user_spotify_client(refresh_token: str) -> "SpotifyUserClient":
    token_info = create_spotify_oauth().refresh_access_token(refresh_token)
    return SpotifyUserClient(Spotify(auth=token_info["access_token"]))


class SpotifyUserClient:
    def __init__(self, spotify: Spotify):
        self.spotify = spotify

    def fetch_recent_tracks(self, after_timestamp: str | None = None) -> list[dict[str, str]]:
        """Read one page and exclude plays at or before the saved cursor."""
        results = self.spotify.current_user_recently_played(limit=RECENT_PLAY_LIMIT)
        cutoff = isoparse(after_timestamp) if after_timestamp else None
        if cutoff is not None and cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        items = results["items"]
        recent = [item for item in items if cutoff is None or isoparse(item["played_at"]) > cutoff]
        if len(items) >= RECENT_PLAY_LIMIT and len(recent) == len(items):
            logger.warning("spotify_recent_plays_page_full", raw_play_count=len(items), page_limit=RECENT_PLAY_LIMIT)

        tracks = []
        for item in recent:
            track = item["track"]
            album = track["album"]
            tracks.append({
                "track_spid": track["id"],
                "album_id": album["id"],
                "album_name": album["name"],
                "artist": ", ".join(artist["name"] for artist in album["artists"]),
                "played_at": item["played_at"],
            })
        return tracks

    def fetch_album_facts(self, album_id: str) -> dict[str, str | int]:
        album = self.spotify.album(album_id)
        return {"album_type": album["album_type"], "total_tracks": album["total_tracks"]}
