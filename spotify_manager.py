from datetime import timezone

from dateutil.parser import isoparse
from spotipy.oauth2 import SpotifyOAuth
from spotipy import Spotify
import structlog


class CredentialsManager:
    def get_spotify_client(self, scopes, local_credentials):
        credentials = local_credentials
        if not all(key in credentials for key in ("client_id", "client_secret", "redirect_uri")):
            raise ValueError("Missing required Spotify credentials in local_credentials")

        sp_oauth = SpotifyOAuth(
            client_id=credentials["client_id"],
            client_secret=credentials["client_secret"],
            redirect_uri=credentials["redirect_uri"],
            scope=" ".join(scopes),
            cache_handler=None,  # disable .cache file
        )

        token_info = sp_oauth.refresh_access_token(credentials["refresh_token"])

        return Spotify(auth=token_info["access_token"])


class SpotifyAPI:
    """Read recent plays and their album metadata for tracking."""

    SCOPES = ["user-read-recently-played"]

    def __init__(self, local_credentials: dict):
        """
        Initializes the Spotify client.
        """
        self.sp = CredentialsManager().get_spotify_client(
            self.SCOPES, local_credentials
        )

    def fetch_recent_tracks(self, after_timestamp=None):
        """Read one recent-play page and exclude plays at or before the saved cursor."""
        results = self.sp.current_user_recently_played(limit=50)

        cutoff = isoparse(after_timestamp) if after_timestamp else None
        if cutoff is not None and cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        items = results["items"]
        recent = [item for item in items if cutoff is None or isoparse(item["played_at"]) > cutoff]
        # A full page newer than the cursor may leave older plays outside the result.
        if len(items) >= 50 and len(recent) == len(items):
            structlog.get_logger(__name__).warning(
                "spotify_recent_plays_page_full", raw_play_count=len(items), page_limit=50
            )
        tracks = []
        for item in recent:
            played_at = item["played_at"]

            track = item["track"]
            album = track["album"]

            tracks.append(
                {
                    "track_spid": track["id"],
                    "track_name": track["name"],
                    "album_id": album["id"],
                    "album_name": album["name"],
                    "artist": ", ".join(a["name"] for a in album["artists"]),
                    "played_at": played_at,
                }
            )

        return tracks

    def fetch_album_metadata(self, album_id):
        return self.sp.album(album_id)
