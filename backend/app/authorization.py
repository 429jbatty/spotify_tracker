"""Detached authority captured when a request authenticates a profile owner."""

from dataclasses import dataclass


def normalize_account_email(email: str) -> str:
    normalized = email.strip().casefold()
    if not normalized or "@" not in normalized:
        raise ValueError("Google did not return a valid email address.")
    return normalized


@dataclass(frozen=True, slots=True)
class AuthorizedProfile:
    profile_id: int
    profile_uuid: str
    user_slug: str
    actor_account_id: int

    def __post_init__(self) -> None:
        if (
            type(self.profile_id) is not int or type(self.actor_account_id) is not int
            or not isinstance(self.profile_uuid, str) or not self.profile_uuid
            or not isinstance(self.user_slug, str) or not self.user_slug
        ):
            raise TypeError("An authorized profile requires all four identity fields.")


class ProfileAuthorityChanged(Exception):
    """The profile or its owner changed since request authorization."""

    def __init__(self) -> None:
        super().__init__("The profile or its owner changed. Please try again.")
