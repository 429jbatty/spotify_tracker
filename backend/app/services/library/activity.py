"""Best-effort structured events for committed owner changes."""

import structlog


def emit_activity(identity, record, events):
    """Report committed actions without turning a logging error into a failed request.

    Args:
        identity: Pair of internal user ID and current profile slug.
        record: Album ID and display names in the committed response.
        events: Event names and bounded, non-sensitive action data.
    """
    user_id, profile_slug = identity
    for event, details in events:
        try:
            structlog.get_logger(__name__).info(
                event, user_id=user_id, profile_slug=profile_slug, album_id=record["id"],
                album_artist=record["artist"], album_title=record["name"], action_source="manual", **details,
            )
        except Exception:
            continue
