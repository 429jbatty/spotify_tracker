"""Resolve shared submitted-song mappings without assigning album context."""

from dataclasses import dataclass
import re

from unidecode import unidecode

from backend.app.clients import listenbrainz as lb, musicbrainz as mb

from .listening_lookup import LookupDeferred
from .reference import compatible_duration, credit_name, credit_names, positive_number, public_mbid, same_credit, same_words


@dataclass(frozen=True)
class RecordingResult:
    """A completed automatic lookup result safe to store in the shared mapping."""

    mbid: str | None
    match_type: str


def _cleaned_key(text):
    """Normalize concatenated index input as the pinned service does."""
    return unidecode(re.sub(r"[^\w]+", "", text).lower())


def upstream_recordings(queries):
    """Batch distinct inputs without sending duplicate upstream cleaned keys.

    Args:
        queries: Public music fields from due submitted identities.

    Returns:
        Positive recording matches. Omitted rows require independent lookup.
    """
    batch, keys, release_keys = [], set(), set()
    for query in queries:
        base = query.artist + query.title
        key = _cleaned_key(base)
        release_key = _cleaned_key(base + query.release) if query.release else None
        if (not key or key in keys or release_key in release_keys
                or sum(map(len, query.payload().values())) > lb.INPUT_LENGTH_LIMIT):
            continue
        keys.add(key)
        if release_key:
            release_keys.add(release_key)
        batch.append(query)
        if len(batch) >= lb.LOOKUP_LIMIT:
            break
    try:
        hits = lb.lookup_recordings(tuple(batch))
    except mb.MetadataUnavailable:
        return {}
    matches = {}
    for query, (row, rule) in hits.items():
        mbid = public_mbid(row.get("recording_mbid"))
        # Recheck returned music text as well as echoed request keys. The upstream
        # canonical artist/title and artist/title/release indexes use concatenation.
        if mbid and same_words(row.get("recording_name"), query.title) and same_words(
            row.get("artist_credit_name"), query.artist,
        ):
            matches[query] = RecordingResult(mbid, rule)
    return matches


def find_recording(budget, query, duration_ms):
    """Validate an unambiguous, exact MusicBrainz recording result.

    Args:
        budget: Per-pass request memo and limit.
        query: Submitted artist/title and optional album text.
        duration_ms: Catalog duration, independent from milliseconds played.

    Returns:
        RecordingResult with a hit or a completed no-match, or None for ambiguity.

    Raises:
        LookupDeferred: The provider search was truncated.
    """
    page = budget.fetch(mb.find_recordings, query.artist, query.title)
    if not page.complete:
        raise LookupDeferred("recording_search_truncated")
    exact = {}
    contextual = {}
    for recording in page.items:
        mbid = public_mbid(recording.get("id"))
        if not mbid or not recording.get("title") or not credit_name(recording):
            raise mb.MetadataUnavailable("Incomplete MusicBrainz recording identity")
        if (not same_words(recording.get("title"), query.title)
                or not same_credit(query.artist, credit_name(recording), credit_names(recording))
                or not compatible_duration(duration_ms, positive_number(recording.get("length")))):
            continue
        exact[mbid] = recording
        if query.release and any(same_words(release.get("title"), query.release)
                                 for release in recording.get("release-list", [])):
            contextual[mbid] = recording
    matches = contextual or exact
    if len(matches) == 1:
        return RecordingResult(next(iter(matches)), "exact_match")
    return None if matches else RecordingResult(None, "no_match")
