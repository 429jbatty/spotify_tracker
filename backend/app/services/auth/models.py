"""Values shared by auth operations and callers."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    id: int
    email: str


class AuthRejected(Exception):
    """An expected authentication or profile policy rejection."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
