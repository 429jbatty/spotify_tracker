"""Best-effort events for committed, explicitly manual collection changes."""

import structlog

from backend.app.database.repositories.album_library import AlbumChange


def added_events(change: AlbumChange) -> list[tuple[str, dict]]:
    events = [("album_manually_added", {})] if change.membership_added else []
    events.extend(("album_listen_added", {"listened_at": date}) for date in change.listens_added)
    return events


def emit_activity(identity: tuple[int, str], change: AlbumChange, events: list[tuple[str, dict]]) -> None:
    """Report committed actions even if an individual event cannot be logged."""
    user_id, profile_slug = identity
    for event, details in events:
        try:
            structlog.get_logger(__name__).info(
                event, user_id=user_id, profile_slug=profile_slug, album_id=change.album_id,
                album_artist=change.artist, album_title=change.title, action_source="manual", **details,
            )
        except Exception:
            # A logging failure must not turn a committed change into an apparent failed request.
            continue
