"""Eligibility rules for Spotify live synchronization."""

from backend.app.database.models import User


SPOTIFY_SYNC_UNAVAILABLE_MESSAGE = (
    "Spotify sync is currently available only to profiles with existing access."
)


class SpotifySyncAccessUnavailable(PermissionError):
    """Raised when a profile is not entitled to use Spotify live sync."""


def is_spotify_sync_eligible(profile: User) -> bool:
    return profile.is_active and profile.spotify_sync_enabled


def require_spotify_sync_access(profile: User) -> None:
    if not is_spotify_sync_eligible(profile):
        raise SpotifySyncAccessUnavailable(SPOTIFY_SYNC_UNAVAILABLE_MESSAGE)
