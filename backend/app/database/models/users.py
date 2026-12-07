"""Profiles, durable ownership records and non-listening application state."""

from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

if TYPE_CHECKING:
    from .authentication import Account
    from .spotify import UserSpotifyCredentials


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("profile_uuid", name="uq_users_profile_uuid"),
        Index(
            "uq_users_owner_account_id",
            "owner_account_id",
            unique=True,
            sqlite_where=text("owner_account_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    owner_account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"),
        nullable=True,
    )
    spotify_sync_enabled: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="0",
    )

    profile_uuid: Mapped[str] = mapped_column(String(36), default=lambda: str(uuid4()))

    owner_account: Mapped["Account | None"] = relationship(back_populates="profiles")

    app_state: Mapped[list["UserAppState"]] = relationship(back_populates="user")
    spotify_credentials: Mapped["UserSpotifyCredentials | None"] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class UserAppState(Base):
    __tablename__ = "user_app_state"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_user_app_state_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key: Mapped[str] = mapped_column(String, index=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)

    user: Mapped[User] = relationship(back_populates="app_state")
