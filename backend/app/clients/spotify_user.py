"""Read Spotify account identity and recent plays using its access token."""

from spotipy import Spotify
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyOAuth

from backend.app.config import get_settings
from backend.app.observability.measurements import remote


RECENT_PLAY_LIMIT = 50
RECENT_PLAY_SCOPE = "user-read-recently-played"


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


@remote("spotify", "refresh_token")
def create_user_spotify_client(refresh_token: str) -> "SpotifyUserClient":
    token_info = create_spotify_oauth().refresh_access_token(refresh_token)
    return SpotifyUserClient(Spotify(auth=token_info["access_token"]))


class SpotifyUserClient:
    def __init__(self, spotify: Spotify):
        self.spotify = spotify

    @remote("spotify", "account_identity")
    def account_id(self) -> str:
        """Read the provider account bound to the currently refreshed token."""
        account_id = self.spotify.current_user().get("id")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("Spotify did not return a usable account identity.")
        return account_id

    @remote("spotify", "recent_plays")
    def fetch_recent_plays(self) -> list[dict]:
        """Read one native page without mutating source timestamps or payloads."""
        results = self.spotify.current_user_recently_played(limit=RECENT_PLAY_LIMIT)
        items = results.get("items")
        if not isinstance(items, list):
            raise ValueError("Spotify returned an invalid recent plays page.")
        return items
