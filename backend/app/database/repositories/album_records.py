"""Format the single catalog and history model for API and credit consumers."""

from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from backend.app.user_tags import normalize_user_tags


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
CATALOG_RECORD_FIELDS = (
    "id", "album_key", "artist", "name", "artist_mbid", "release_group_mbid",
    "release_mbid", "label", "release_year", "release_month", "release_day",
    "image_url", "remote_image_url", "local_image_path",
)
LISTEN_PRECISIONS = {"year", "month", "date", "timestamp"}

LEGACY_ORIGINS = {
    "manual": "manual", "spotify_sync": "spotify_sync",
    "spotify_import": "spotify_import", "spotify_export": "spotify_import",
    "spotify_export_upload": "spotify_import", "lastfm": "lastfm_import",
    "lastfm_import": "lastfm_import", "csv": "csv_upload", "csv_upload": "csv_upload",
}


def listen_origins(listen, *, automatic=None):
    """Normalize recorded provenance without guessing from album metadata."""
    if listen.source == "manual":
        return ["manual"]
    if listen.source == "legacy":
        original = (listen.legacy_context_json or {}).get("original_source")
        return [LEGACY_ORIGINS.get(str(original or "").strip().lower(), "unknown")]
    return sorted(set(automatic or ["unknown"]))


def album_display_key(artist: str, title: str) -> str:
    return f"{artist} - {title}"


def listen_time(value: str) -> tuple[int, str, str]:
    """Parse an owner-entered calendar date or offset-qualified date/time.

    Args:
        value: ISO calendar date or timestamp with a UTC offset.

    Returns:
        UTC epoch microseconds, display input, and its precision.
    """
    value = value.strip()
    try:
        if len(value) == 10:
            moment = datetime.combine(date.fromisoformat(value), time.min, timezone.utc)
            precision = "date"
        else:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo is None:
                raise ValueError
            precision = "timestamp"
        delta = moment - EPOCH
        return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds, value, precision
    except (OverflowError, ValueError):
        raise ValueError("Enter a valid date or a timestamp with a UTC offset.") from None


def iso_time(moment_us: int) -> str:
    """Render a saved instant without floating-point conversion."""
    return (EPOCH + timedelta(microseconds=moment_us)).isoformat()


def listen_record(listen, *, origins=None) -> dict[str, Any]:
    """Preserve original calendar precision and acquisition label on legacy history.

    Args:
        listen: Persisted listen from the application listening registry.
    """
    context = listen.legacy_context_json or {}
    if listen.source == "legacy":
        display = context.get("edited_listened_at", context.get("original_listened_at"))
        precision = context.get("edited_precision", context.get("precision"))
        if not isinstance(display, str) or precision not in LISTEN_PRECISIONS:
            display, precision = iso_time(listen.listened_at_us), "timestamp"
    else:
        display, precision = iso_time(listen.listened_at_us), "timestamp"
        # The manual date input is stored at UTC midnight. Automatic history
        # always has a measured crossing instant, including at midnight.
        if listen.source == "manual" and listen.listened_at_us % 86_400_000_000 == 0:
            display, precision = display[:10], "date"
    result = {"id": listen.id, "listened_at": display, "source": listen.source, "precision": precision,
              "origins": listen_origins(listen, automatic=origins)}
    if context.get("original_source"):
        result["original_source"] = context["original_source"]
    if context.get("original_listened_at"):
        result["original_listened_at"] = context["original_listened_at"]
    return result


def display_tracks(metadata: dict, tracklist: dict | None) -> list[dict]:
    """Flatten the standard reference, retaining migrated descriptive credits."""
    if tracklist is not None:
        return [{**track, "disc_position": medium["position"]}
                for medium in tracklist["media"] for track in medium["tracks"]]
    return metadata.get("tracklist") or []


def display_record(album) -> dict[str, Any]:
    """Project safe album metadata and prefer the usable cached artwork URL."""
    metadata = album.metadata_json
    record = {
        **{key: metadata[key] for key in (
            "primary_type", "secondary_types", "genres", "tags", "spotify_url", "musicbrainz_url",
        ) if key in metadata},
        **{key: getattr(album, key) for key in CATALOG_RECORD_FIELDS},
        "tracklist": display_tracks(metadata, album.tracklist_json),
    }
    if album.local_image_path:
        filename = album.local_image_path.removeprefix("artwork/").lstrip("/")
        record["image_url"] = f"/media/artwork/{filename}"
    return record


def library_record(album, membership, listens, *, origins=None) -> dict[str, Any]:
    """Serialize one album and the current profile's independent membership."""
    return {
        **display_record(album),
        "listens": [listen_record(listen, origins=(origins or {}).get(listen.id)) for listen in listens],
        "your_tags": normalize_user_tags(membership.your_tags),
        "rating": membership.rating,
        "notes": membership.notes,
    }
