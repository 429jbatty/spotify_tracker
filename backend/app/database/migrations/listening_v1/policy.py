"""Frozen 0005 legacy conversion rules; do not change after release."""

import hashlib
import json
from datetime import datetime, timezone

DAY_US = 86_400_000_000
WINDOW_US = 2 * DAY_US
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SKIP_REASONS = {
    None, "fwdbtn", "backbtn", "clickrow", "clickside", "endplay", "playbtn",
    "remote", "logout", "popup", "trackerror", "unexpected-exit",
    "unexpected-exit-while-paused", "unknown",
}


def digest(value):
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()


def legacy_time(value):
    """Date-only midnight is a sort value; original calendar date remains authoritative."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing time")
    date_only = len(value) == 10
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None and not date_only:
        raise ValueError("naive timestamp needs an explicit source timezone")
    if date_only:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt.astimezone(timezone.utc) - EPOCH
    micros = delta.days * DAY_US + delta.seconds * 1_000_000 + delta.microseconds
    return micros, "date" if date_only else "timestamp"


def legacy_guard(value):
    micros, precision = legacy_time(value)
    # Unknown legacy date timezone: include every UTC instant that can bear that
    # calendar date at offsets -12..+14, then allow either historical timestamp convention.
    lower = micros - 14 * 3_600_000_000 if precision == "date" else micros
    upper = micros + DAY_US + 12 * 3_600_000_000 - 1 if precision == "date" else micros
    return lower - WINDOW_US, upper + WINDOW_US


def overlaps(anchors, album_id, first_us, last_us):
    """Conservative hold, never automatic suppression of an uncertain repeat."""
    return any(a["album_id"] == album_id and first_us <= a["upper_us"]
               and last_us >= a["lower_us"] for a in anchors)


def legacy_flag(value):
    """Interpret the recognized flags accepted by the legacy source parser."""
    if value is None:
        return False
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        flag = value.strip().casefold()
        if flag in {"true", "1", "yes"}:
            return True
        if flag in {"false", "0", "no"}:
            return False
    raise ValueError("unrecognized legacy boolean flag; run preflight")


def native_spotify(row):
    payload = json.loads(row["raw_payload"])
    if not isinstance(payload, dict):
        raise ValueError("report is not an object")
    extended = "ts" in payload
    if extended:
        title = payload.get("master_metadata_track_name")
        artist = payload.get("master_metadata_album_artist_name")
        album = payload.get("master_metadata_album_album_name")
        source_time = payload.get("ts")
        played = payload.get("ms_played")
        native_key = ["spotify-extended-v1", source_time, payload.get("spotify_track_uri"),
                      title, artist, album, played]
    else:
        title, artist = payload.get("trackName"), payload.get("artistName")
        album, source_time, played = None, payload.get("endTime"), payload.get("msPlayed")
        native_key = ["spotify-basic-v1", source_time, title, artist, played]
    if not all(isinstance(v, str) and v.strip() for v in (title, artist)):
        raise ValueError("missing native title/artist")
    if album is not None and not isinstance(album, str):
        raise ValueError("invalid native album")
    if not isinstance(played, int) or isinstance(played, bool) or played < 0:
        raise ValueError("invalid played duration")
    # The existing basic adapter interprets endTime as UTC. This is explicitly
    # labeled inferred source convention, not a claim that the original had a zone.
    if not extended:
        if not isinstance(source_time, str):
            raise ValueError("missing native time")
        source_time = source_time.replace(" ", "T") + "+00:00"
    time_us, precision = legacy_time(source_time)
    if precision != "timestamp":
        raise ValueError("song report has no timestamp")
    stored_us, _ = legacy_time(row["played_at"])
    if time_us != stored_us:
        raise ValueError("native/stored time conflict")
    reason = None
    if legacy_flag(payload.get("incognito_mode")):
        reason = "incognito"
    elif extended and played < 30_000 and (
        legacy_flag(payload.get("skipped"))
        or ("reason_end" in payload and payload["reason_end"] in SKIP_REASONS)
    ):
        reason = "short_skip"
    # Native source lacks catalog duration/position. Never substitute played time
    # or the previously added _spotify_* enrichment into the submitted identity.
    fields = [title.lower(), artist.lower(), album.lower() if album is not None else None,
              None, None]
    return {
        "title": title, "artist": artist, "release_name": album,
        "native_source_time": payload.get("ts") if extended else payload.get("endTime"),
        "source_precision": "second" if extended else "minute",
        "time_us": time_us, "identity_key": digest(fields),
        "replay_key": digest(native_key), "format": "extended" if extended else "basic",
        "admission_exclusion": reason,
    }


def planned_disposition(*, exclusion, previously_processed, potential_overlap):
    if exclusion:
        return "source_excluded"
    if previously_processed:
        return "completion_excluded"
    if potential_overlap:
        return "hold_legacy_overlap"
    return "eligible_pending_resolution"
