"""Profile-scoped review of actionable import conflicts."""

from datetime import datetime
import re
from typing import Literal

from pydantic import BaseModel

from backend.app.database.repositories.ingestion_source_repository import IngestionSourceRepository
from backend.app.database.repositories.listening.transaction import listening_write
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.services.auth.entrypoints import require_current_profile
from backend.app.services.listening.plays import iso_time


class ImportConflict(BaseModel):
    """One retained report requiring an owner decision."""

    event_id: int | None = None
    review_ref: str | None = None
    listened_at: str | None = None
    precision: Literal["year", "month", "date", "timestamp"] | None = None
    title: str
    artist: str
    album: str | None
    reason: str
    match_status: str | None = None
    diagnostic: str | None = None


def _require_receipt(session, user_id, source_id):
    source = IngestionSourceRepository(session).require(user_id, source_id)
    if source.kind != "import" or source.provider not in ("spotify", "lastfm"):
        raise KeyError("Import receipt not found")
    return source


def conflicts(session, user_id, source_id):
    """Return bounded actionable conflicts; pending and partial events stay out."""
    source = _require_receipt(session, user_id, source_id)
    rows = SongEventRepository(session).review_conflicts(user_id, source_id)
    modern = [
        ImportConflict(
            event_id=event.id, listened_at=iso_time(event.listened_at_us), precision="timestamp",
            title=submitted.title, artist=submitted.artist, album=submitted.release_name,
            reason=(event.resolution_json or {}).get("reason", "conflict"),
        )
        for event, submitted in rows
    ]
    legacy = [
        _legacy_conflict(item)
        for item in source.progress_json.get("legacy_review_candidates", [])
        if isinstance(item, dict) and isinstance(item.get("review_ref"), str)
    ]
    return modern + legacy


def _legacy_conflict(item):
    """Project the retained candidate date and diagnostic without inventing a time.

    Args:
        item: Owned migration review candidate stored on the import receipt.
    """
    value = item.get("listened_at")
    listened_at = value if isinstance(value, str) and value.strip() else None
    precision = None
    if listened_at and re.fullmatch(r"\d{4}(?:-\d{2}){0,2}", listened_at):
        precision = {4: "year", 7: "month", 10: "date"}[len(listened_at)]
    elif listened_at:
        try:
            datetime.fromisoformat(listened_at.replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            precision = "timestamp"
    return ImportConflict(
        review_ref=item["review_ref"], listened_at=listened_at, precision=precision,
        title=item.get("track") or "Album candidate", artist=item.get("artist") or "Unknown artist",
        album=item.get("album"), reason="legacy_candidate_review",
        match_status=item.get("match_status"), diagnostic=item.get("error_message"),
    )


def dismiss(session, profile, source_id, event_id):
    """Exclude one conflict after rechecking ownership under the write lock."""
    with listening_write(session):
        require_current_profile(session, profile)
        _require_receipt(session, profile.profile_id, source_id)
        SongEventRepository(session).dismiss_conflict(profile.profile_id, source_id, event_id)


def dismiss_legacy(session, profile, source_id, candidate_id):
    """Dismiss one migrated review candidate and rebuild its unpublished windows."""
    from backend.app.services.listening.completion import rebuild_affected
    from backend.app.services.listening.plays import utc_us

    with listening_write(session):
        require_current_profile(session, profile)
        source = _require_receipt(session, profile.profile_id, source_id)
        candidates = source.progress_json.get("legacy_review_candidates", [])
        review_ref = f"legacy:{source_id}:{candidate_id}"
        candidate = next((item for item in candidates if item.get("review_ref") == review_ref), None)
        if candidate is None:
            raise KeyError("Review candidate not found for receipt")
        ids = [value for value in candidate.get("song_event_ids", []) if type(value) is int and value > 0]
        pairs = SongEventRepository(session).exclude_unpublished(profile.profile_id, ids)
        source.progress_json = {**source.progress_json,
                                "legacy_review_candidates": [item for item in candidates if item is not candidate]}
        session.flush()
        rebuild_affected(session, pairs, utc_us())
