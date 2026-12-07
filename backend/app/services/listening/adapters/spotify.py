"""Adapt Spotify poll and ZIP reports to counted-play evidence."""

from dataclasses import dataclass
from datetime import datetime, timezone
import re

from backend.app.clients.spotify_catalog import SpotifyCatalogTrack
from backend.app.database.listening_validation import integer, object_json
from backend.app.services.listening.plays import (
    PlayCandidate, MAX_DURATION_MS, OriginalPlay, SkipReason, SkippedPlay, stable_key, utc_us,
)


# MetaBrainz ListenBrainz server, GPL-2.0, pinned at 15fb4f9c5612298d56731539d34d098b1e76a917.
# These are the provider reason codes in background/listens_importer/spotify.py.
SKIP_REASONS = {
    None, "backbtn", "clickrow", "clickside", "endplay", "fwdbtn", "logout",
    "playbtn", "popup", "remote", "trackerror", "unexpected-exit",
    "unexpected-exit-while-paused", "unknown",
}
# Spotify can vary these incidental fields for the same play at different archive
# positions or in later exports. The first report is preserved; an exact item is strict.
EXTENDED_NATIVE_REPLAY_IGNORED_FIELDS = frozenset({"offline_timestamp", "reason_start", "offline", "ip_addr"})
SHORT_SKIP_MS = 30_000
_ISO_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.(\d{1,6}))?(?:Z|[+-]\d{2}:\d{2})")
_TRACK_URI = re.compile(r"spotify:track:[A-Za-z0-9]+")


def _time(source_time, *, basic=False):
    """Parse source time and preserve its represented precision.

    Args:
        source_time: Native timestamp text.
        basic: Whether the source uses the legacy timezone-less UTC minute format.
    """
    if not isinstance(source_time, str):
        raise ValueError("Missing Spotify timestamp")
    if basic:
        # Legacy StreamingHistory reports bare UTC minutes.
        moment = datetime.strptime(source_time, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return utc_us(moment), "minute"
    match = _ISO_TIME.fullmatch(source_time)
    if match is None:
        raise ValueError("Invalid Spotify timestamp")
    digits = match[1]
    precision = "second" if digits is None else "millisecond" if len(digits) <= 3 else "microsecond"
    return utc_us(datetime.fromisoformat(source_time.replace("Z", "+00:00"))), precision


def _flag(payload, key):
    """Read an optional native Spotify boolean without coercing a string.

    Args:
        payload: Original ZIP report.
        key: Name of the privacy or skip flag.
    """
    value = payload.get(key)
    if value is None:
        return False
    if type(value) is not bool:
        raise ValueError("Invalid Spotify privacy or skip flag")
    return value


def _optional_text(value):
    """Validate native text without rewriting the reported value.

    Args:
        value: Spotify metadata field, or None when absent.
    """
    if value is not None and not isinstance(value, str):
        raise ValueError("Invalid Spotify metadata")
    return value


def _optional_id(value):
    """Require a nonblank, null-free identifier when Spotify supplies it.

    Args:
        value: Provider identifier, or None when absent.
    """
    value = _optional_text(value)
    if value is not None and (not value.strip() or "\0" in value):
        raise ValueError("Invalid Spotify supplied identifier")
    return value


def _artists(value):
    """Preserve the order of available Spotify artist credits.

    Args:
        value: Native array of Spotify artist objects, or None.
    """
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("Invalid Spotify artist credits")
    names = [_optional_text(object_json(item).get("name")) for item in value]
    return ", ".join(name.strip() for name in names if name and name.strip()) or None


def _position(value):
    """Validate Spotify's optional one-based disc or track position.

    Args:
        value: Native position field.
    """
    if value is None:
        return None
    if integer(value) <= 0:
        raise ValueError("Invalid Spotify track position")
    return value


@dataclass(frozen=True)
class ParsedZipPlay:
    """Prepared ZIP evidence awaiting optional or required catalog work."""

    original: OriginalPlay
    title: str | None
    artist: str | None
    album: str | None
    uri: str | None
    played_ms: int | None
    member: str
    index: int
    format: str

    @property
    def requires_names(self):
        """Report whether the source lacks either required submitted name."""
        return not (self.title and self.title.strip() and self.artist and self.artist.strip())

    def candidate(self, catalog: SpotifyCatalogTrack | None = None) -> PlayCandidate | SkippedPlay:
        """Combine native text with names supplied by required catalog hydration.

        Args:
            catalog: Provider response for a missing-name item, if available.
        """
        title, artist = self.title, self.artist
        metadata = {"format": self.format, "zip_member": self.member, "row_index": self.index,
                    "time_zone_basis": "inferred UTC" if self.format == "basic" else "reported offset"}
        if self.requires_names:
            if catalog is None or catalog.track_uri != self.uri:
                return SkippedPlay(SkipReason.MISSING_REQUIRED_NAMES)
            try:
                hydrated_artist = _artists(catalog.raw_payload.get("artists"))
            except (TypeError, ValueError):
                return SkippedPlay(SkipReason.INVALID)
            metadata["required_hydration"] = {
                "provider": "spotify", "track_id": catalog.track_id,
                "title": catalog.track_name, "artist": hydrated_artist,
            }
            title = title if title and title.strip() else catalog.track_name
            artist = artist if artist and artist.strip() else hydrated_artist
        return PlayCandidate(
            self.original, title=title, artist=artist, release_name=self.album,
            played_ms=self.played_ms, source_metadata=metadata,
            supplied_ids={"spotify": {"track_uri": self.uri}} if self.uri else {},
        )


def prepare_zip_play(raw, *, member, index, now_us) -> ParsedZipPlay | SkippedPlay:
    """Filter source exclusions and capture stable ZIP evidence before hydration.

    Args:
        raw: Original array item.
        member: Validated ZIP member name.
        index: One-based row position inside the member.
        now_us: Time at which the item was prepared.
    """
    try:
        raw = object_json(raw)
        if _flag(raw, "incognito_mode"):
            return SkippedPlay(SkipReason.INCOGNITO)
        extended = "ts" in raw
        time = raw.get("ts") if extended else raw.get("endTime")
        played = raw.get("ms_played") if extended else raw.get("msPlayed")
        if played is not None and not 0 <= integer(played) <= MAX_DURATION_MS:
            raise ValueError("Invalid Spotify played duration")
        reason = _optional_text(raw.get("reason_end"))
        skipped = _flag(raw, "skipped")
        if extended and played is not None and played < SHORT_SKIP_MS and (
            skipped or ("reason_end" in raw and reason in SKIP_REASONS)
        ):
            return SkippedPlay(SkipReason.SHORT_SKIP)
        uri = _optional_text(raw.get("spotify_track_uri")) if extended else None
        if extended and (not uri or not _TRACK_URI.fullmatch(uri)):
            return SkippedPlay(SkipReason.NOT_MUSIC)
        if extended:
            title = _optional_text(raw.get("master_metadata_track_name"))
            artist = _optional_text(raw.get("master_metadata_album_artist_name"))
            album = _optional_text(raw.get("master_metadata_album_album_name"))
            parts = ["spotify-extended-v1", time, uri, title, artist, album, played]
        else:
            title = _optional_text(raw.get("trackName"))
            artist = _optional_text(raw.get("artistName"))
            album = None
            parts = ["spotify-basic-v1", time, title, artist, played]
        moment, precision = _time(time, basic=not extended)
        original = OriginalPlay(
            f"{member}:{index}", stable_key(parts), time, moment, "end", precision, raw,
            native_replay_ignored_fields=EXTENDED_NATIVE_REPLAY_IGNORED_FIELDS if extended else frozenset(),
        )
        original.validate(now_us)
        return ParsedZipPlay(original, title, artist, album, uri, played, member, index,
                       "extended" if extended else "basic")
    except (TypeError, ValueError, OverflowError):
        return SkippedPlay(SkipReason.INVALID)


def parse_recent_play(raw, *, account_key) -> PlayCandidate | SkippedPlay:
    """Adapt a native Spotify recent-play item using its track artist credit.

    Args:
        raw: Original item returned by Spotify's recent-plays endpoint.
        account_key: Verified Spotify provider account ID.
    """
    try:
        raw = object_json(raw)
        track = object_json(raw.get("track"))
        if track.get("type", "track") != "track":
            return SkippedPlay(SkipReason.NOT_MUSIC)
        album = object_json(track.get("album") if track.get("album") is not None else {})
        time = raw.get("played_at")
        moment, precision = _time(time)
        track_id, uri = _optional_id(track.get("id")), _optional_id(track.get("uri"))
        artist = _artists(track.get("artists"))
        native_track = uri or track_id or [track.get("name"), artist, album.get("name")]
        replay = stable_key(["spotify-poll-v1", account_key, time, native_track])
        original = OriginalPlay(replay.hex(), replay, time, moment, "unspecified", precision, raw)
        track_number = _position(track.get("track_number"))
        ids = {k: value for k, value in {
            "track_id": track_id, "track_uri": uri, "album_id": _optional_id(album.get("id")),
        }.items() if value is not None}
        return PlayCandidate(
            original, title=track.get("name"), artist=artist, release_name=album.get("name"),
            track_number=str(track_number) if track_number is not None else None, duration_ms=track.get("duration_ms"),
            supplied_ids={"spotify": ids}, source_metadata={
                "format": "recent_play", "disc_number": _position(track.get("disc_number")),
                "release_artist": _artists(album.get("artists")),
            },
        )
    except (TypeError, ValueError, OverflowError):
        return SkippedPlay(SkipReason.INVALID)
