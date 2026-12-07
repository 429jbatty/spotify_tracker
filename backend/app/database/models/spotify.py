"""Protected Spotify credentials and OAuth state for profile-owned connections."""

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

if TYPE_CHECKING:
    from .users import User


class UserSpotifyCredentials(Base):
    __tablename__ = "user_spotify_credentials"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id"),
        primary_key=True,
    )
    spotify_user_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    refresh_token: Mapped[str] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_successful_sync_at: Mapped[str | None] = mapped_column(String, nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped["User"] = relationship(back_populates="spotify_credentials")
