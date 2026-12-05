import unittest
from unittest.mock import patch

from spotipy.cache_handler import MemoryCacheHandler

from backend.app.clients import spotify_user


class SpotifyUserClientTests(unittest.TestCase):
    def test_factory_uses_config_and_refreshes_only_the_supplied_token(self):
        settings = {
            "SPOTIFY_CLIENT_ID": "app-id",
            "SPOTIFY_CLIENT_SECRET": "app-secret",
            "SPOTIFY_REDIRECT_URI": "https://example.test/callback",
        }
        with patch.dict("os.environ", settings), \
             patch.object(spotify_user, "SpotifyOAuth") as oauth, \
             patch.object(spotify_user, "Spotify") as provider:
            oauth.return_value.refresh_access_token.return_value = {"access_token": "user-access"}
            client = spotify_user.create_user_spotify_client("user-refresh")

            item = {"track": {"name": "Track"}, "played_at": "2026-01-01T12:00:00Z"}
            provider.return_value.current_user.return_value = {"id": "verified-user"}
            provider.return_value.current_user_recently_played.return_value = {"items": [item]}
            self.assertEqual(client.account_id(), "verified-user")
            self.assertIs(client.fetch_recent_plays()[0], item)
            provider.return_value.current_user_recently_played.assert_called_once_with(limit=50)
            provider.return_value.album.assert_not_called()

        oauth.assert_called_once()
        kwargs = oauth.call_args.kwargs
        self.assertIsInstance(kwargs.pop("cache_handler"), MemoryCacheHandler)
        self.assertEqual(kwargs, {
            "client_id": "app-id",
            "client_secret": "app-secret",
            "redirect_uri": "https://example.test/callback",
            "scope": "user-read-recently-played",
            "show_dialog": False,
        })
        oauth.return_value.refresh_access_token.assert_called_once_with("user-refresh")
        provider.assert_called_once_with(auth="user-access")


if __name__ == "__main__":
    unittest.main()
