"""Register the preserved infrastructure and listening tables on one base."""

from .albums import AlbumCreditFact
from .authentication import (
    Account,
    AccountSession,
    GoogleOAuthState,
    ProfileOwnershipAssignment,
    SpotifyOAuthState,
)
from .base import Base
from .product import product_events
from .release_tracklists import release_tracklists
from .spotify import UserSpotifyCredentials
from .users import User, UserAppState
from . import listening as listening

__all__ = [
    "Account", "AccountSession", "AlbumCreditFact", "Base", "GoogleOAuthState",
    "ProfileOwnershipAssignment", "SpotifyOAuthState", "User", "UserAppState",
    "UserSpotifyCredentials", "listening", "product_events", "release_tracklists",
]
