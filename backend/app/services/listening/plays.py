"""Provider-neutral play evidence, validation, and UTC time helpers."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import json

from backend.app.database.listening_validation import integer, object_json, submission_key


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SECOND_US = 1_000_000
# ListenBrainz's counted-listen bounds, expressed in Albumary's time units.
MIN_LISTENED_US = 1_033_430_400 * SECOND_US
FUTURE_SKEW_US = 3600 * SECOND_US
# The upstream limit is 24 days (24 hours per day), not one day.
MAX_DURATION_MS = 24 * 24 * 60 * 60 * 1000


def utc_us(moment=None):
    """Convert an aware datetime to exact UTC microseconds without a float.

    Args:
        moment: A timezone-aware datetime, defaulting to the current UTC time.
    """
    delta = (moment or datetime.now(timezone.utc)) - EPOCH
    return delta // timedelta(microseconds=1)


def iso_time(moment_us):
    """Format a persisted UTC instant for API responses.

    Args:
        moment_us: UTC epoch microseconds.
    """
    return (EPOCH + timedelta(microseconds=moment_us)).isoformat()


def stable_key(parts):
    """Hash original provider identity fields in stable JSON encoding.

    Args:
        parts: JSON-compatible original fields, including the provider namespace.
    """
    encoded = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).digest()


def _text(value, *, required=False):
    """Apply the upstream whitespace and absent optional text rules.

    Args:
        value: Source or required-hydration metadata value.
        required: Whether blank and absent values are errors.
    """
    if value is None and not required:
        return None
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("Invalid text metadata")
    normalized = value.strip()
    if required and not normalized:
        raise ValueError("Missing title or artist")
    return normalized or None


def _duration(value, *, allow_zero=False):
    """Validate milliseconds as an exact bounded integer.

    Args:
        value: Catalog duration or elapsed play evidence.
        allow_zero: Whether a source-reported zero elapsed duration is valid.
    """
    if value is not None and not (0 if allow_zero else 1) <= integer(value) <= MAX_DURATION_MS:
        raise ValueError("Invalid duration")
    return value


def _check_native_text(value):
    """Reject Unicode nulls in original JSON without modifying the report.

    Args:
        value: A decoded native JSON value.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or "\0" in key:
                raise ValueError("Invalid source JSON key")
            _check_native_text(item)
    elif isinstance(value, list):
        for item in value:
            _check_native_text(item)
    elif isinstance(value, str):
        if "\0" in value:
            raise ValueError("Invalid source JSON text")
    elif value is not None and type(value) not in (bool, int, float):
        raise ValueError("Invalid source JSON value")


@dataclass(frozen=True, init=False)
class OriginalPlay:
    """Stable native identity and the report captured before hydration."""

    item_key: str
    replay_key: bytes
    source_time: str
    listened_at_us: int
    time_semantics: str
    precision: str
    _payload_json: str = field(repr=False)
    native_replay_ignored_fields: frozenset[str] = frozenset()

    def __init__(self, item_key, replay_key, source_time, listened_at_us, time_semantics, precision, payload,
                 *, native_replay_ignored_fields: frozenset[str] = frozenset()):
        """Capture detached native evidence before required hydration.

        Args:
            item_key: Source-local identity.
            replay_key: Stable replay digest for the original provider fields.
            source_time: Native timestamp text.
            listened_at_us: Normalized UTC epoch microseconds.
            time_semantics: Meaning of the provider timestamp.
            precision: Precision represented by the provider timestamp.
            payload: Decoded native JSON object.
            native_replay_ignored_fields: Adapter-defined top-level fields ignored for distinct native replay items.

        Raises:
            ValueError: The payload is malformed or contains invalid text.
            TypeError: The payload contains non-JSON values.
        """
        payload = object_json(payload)
        _check_native_text(payload)
        for name, value in (
            ("item_key", item_key), ("replay_key", replay_key), ("source_time", source_time),
            ("listened_at_us", listened_at_us), ("time_semantics", time_semantics), ("precision", precision),
            ("_payload_json", _encode(payload)), ("native_replay_ignored_fields", native_replay_ignored_fields),
        ):
            object.__setattr__(self, name, value)

    @property
    def payload(self):
        """Return a detached copy of the native provider report."""
        return json.loads(self._payload_json)

    def validate(self, now_us):
        """Check original evidence and the counted-listen time policy.

        Args:
            now_us: Acquisition time used for the future-skew check.
        """
        if not MIN_LISTENED_US <= integer(self.listened_at_us) <= integer(now_us) + FUTURE_SKEW_US:
            raise ValueError("Time is outside the accepted listen range")
        if self.time_semantics not in {"start", "end", "unspecified"}:
            raise ValueError("Invalid source time semantics")
        if self.precision not in {"minute", "second", "millisecond", "microsecond"}:
            raise ValueError("Invalid timestamp precision")
        _text(self.item_key, required=True)
        _text(self.source_time, required=True)
        if not isinstance(self.replay_key, bytes) or len(self.replay_key) != 32:
            raise ValueError("Invalid native identity digest")


@dataclass(frozen=True)
class PlayCandidate:
    """Pure provider output awaiting shared counted-play validation."""

    original: OriginalPlay
    title: str | None
    artist: str | None
    release_name: str | None = None
    track_number: str | None = None
    duration_ms: int | None = None
    played_ms: int | None = None
    source_metadata: dict | None = field(default=None, repr=False)
    supplied_ids: dict | None = field(default=None, repr=False)


@dataclass(frozen=True, init=False)
class AcceptedPlay:
    """Validated submitted identity with detached immutable provenance."""

    original: OriginalPlay
    title: str
    artist: str
    release_name: str | None
    track_number: str | None
    duration_ms: int | None
    _report_json: str = field(repr=False)

    def __init__(self, candidate: PlayCandidate, *, now_us: int):
        """Validate a candidate before constructing accepted evidence.

        Args:
            candidate: Parsed provider report, with required hydration applied.
            now_us: Acquisition timestamp for the future-skew check.

        Raises:
            ValueError: The candidate violates the common counted-play rules.
            TypeError: The candidate or original evidence is the wrong type.
        """
        if type(candidate) is not PlayCandidate or type(candidate.original) is not OriginalPlay:
            raise TypeError("Expected a parsed play candidate")
        original = candidate.original
        original.validate(now_us)
        metadata = dict(object_json({} if candidate.source_metadata is None else candidate.source_metadata))
        if candidate.played_ms is not None:
            metadata["played_ms"] = _duration(candidate.played_ms, allow_zero=True)
        report = {
            "source_payload": original.payload,
            "source_metadata": metadata,
            "supplied_ids": object_json({} if candidate.supplied_ids is None else candidate.supplied_ids),
        }
        _check_native_text(report)
        for name, value in (
            ("original", original), ("title", _text(candidate.title, required=True)),
            ("artist", _text(candidate.artist, required=True)), ("release_name", _text(candidate.release_name)),
            ("track_number", _text(candidate.track_number)), ("duration_ms", _duration(candidate.duration_ms)),
            ("_report_json", _encode(report)),
        ):
            object.__setattr__(self, name, value)

    @property
    def report(self):
        """Return a detached copy of the complete provenance envelope."""
        return json.loads(self._report_json)

    def identity_key(self):
        """Return the same five-field key used by the persistence repository."""
        return submission_key(self.title, self.artist, self.release_name, self.track_number, self.duration_ms)


class SkipReason(str, Enum):
    """Fixed categories recorded for source items excluded during acquisition."""

    INVALID = "invalid"
    NOW_PLAYING = "now_playing"
    BEFORE_ACTIVATION = "before_activation"
    SOURCE_FILTERED = "source_filtered"
    INCOGNITO = "incognito"
    NOT_MUSIC = "not_music"
    SHORT_SKIP = "short_skip"
    MISSING_REQUIRED_NAMES = "missing_required_names"


@dataclass(frozen=True)
class SkippedPlay:
    """A bounded diagnostic with no source payload or private fields."""

    reason: SkipReason

    def __post_init__(self):
        """Require a predefined diagnostic category.

        Raises:
            ValueError: The supplied reason has no matching skip category.
        """
        object.__setattr__(self, "reason", SkipReason(self.reason))


@dataclass(frozen=True, init=False)
class RecheckOriginal:
    """Internal request to verify an original under the repository write lock."""

    original: OriginalPlay

    def __init__(self, original: OriginalPlay, *, now_us: int):
        """Capture validated native evidence for a repository replay lookup.

        Args:
            original: Detached provider evidence to compare to the retained row.
            now_us: Acquisition timestamp used for the counted-listen time check.

        Raises:
            TypeError: The original is the wrong type.
            ValueError: The original violates the counted-listen rules.
        """
        if type(original) is not OriginalPlay:
            raise TypeError("Expected original play evidence")
        original.validate(now_us)
        object.__setattr__(self, "original", original)


def validate_play(candidate: PlayCandidate, now_us: int) -> AcceptedPlay | SkippedPlay:
    """Apply the shared counted-play rules and return a bounded diagnostic on failure.

    Args:
        candidate: Parsed provider report, with required hydration applied.
        now_us: Acquisition timestamp in UTC microseconds.

    Returns:
        Validated evidence or the invalid-input skip reason.
    """
    try:
        return AcceptedPlay(candidate, now_us=now_us)
    except (TypeError, ValueError, OverflowError):
        return SkippedPlay(SkipReason.INVALID)


def _encode(value):
    """Serialize evidence deterministically for storage in an immutable value.

    Args:
        value: JSON-compatible provider evidence.

    Returns:
        JSON text with stable object key order.
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
