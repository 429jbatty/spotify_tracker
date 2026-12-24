"""MusicBrainz completion references and per-play position evidence."""

from collections import defaultdict
from dataclasses import dataclass, replace
import re
import unicodedata

from backend.app.database.listening_validation import track_positions, uuid_text

from .records import _extract_recording_credits, artist_credit_name


# Allow normal catalog-length rounding and encoding differences up to 3 seconds.
CATALOG_LENGTH_TOLERANCE_MS = 3_000
# Only strip a complete trailing marketing label. Words within a title and
# musical variants such as live, remix, and rerecorded stay part of the title.
_EXPANSION_LABEL = (
    r"deluxe(?:\s+(?:edition|version))?|expanded(?:\s+(?:edition|version))?|bonus\s+(?:edition|tracks?)|"
    r"(?:\d+(?:st|nd|rd|th)?\s+)?anniversary(?:\s+edition)?|"
    r"collector(?:[’']s)?\s+edition|special\s+edition"
)
_MARKETING_LABEL = rf"(?:{_EXPANSION_LABEL}|(?:\d{{4}}\s+)?remaster(?:ed)?(?:\s+\d{{4}})?)"
_MARKETING_SUFFIX = re.compile(
    rf"(?:\s*\(\s*{_MARKETING_LABEL}\s*\)|\s*\[\s*{_MARKETING_LABEL}\s*\]"
    rf"|\s*[-–—:]\s*{_MARKETING_LABEL}|\s+{_MARKETING_LABEL})\s*$",
    re.I,
)
_EXPANSION = re.compile(rf"\b(?:{_EXPANSION_LABEL})\b", re.I)


def public_mbid(value):
    """Return a canonical identifier from verified provider data, if present."""
    try:
        return uuid_text(value.lower()) if isinstance(value, str) else None
    except ValueError:
        return None


def full_words(value):
    """Compare titles and credits while retaining all edition wording."""
    value = unicodedata.normalize("NFKC", value or "").casefold().replace("&", " and ")
    return " ".join(re.findall(r"[^\W_]+", value))


def same_words(first, second):
    """Test nonempty title or artist text for normalized equality."""
    return bool(first and second and full_words(first) == full_words(second))


def base_album_title(value):
    """Remove one recognized trailing marketing label for a fallback search.

    Args:
        value: Full reported album or MusicBrainz release title.
    """
    title = (value or "").strip()
    match = _MARKETING_SUFFIX.search(title)
    if match and (base := title[:match.start()].strip()):
        return base
    return title


def expansion_label(value):
    """Recognize a label that suggests a release expanded for reissue.

    Args:
        value: Release disambiguation text or a verified trailing title qualifier.
    """
    return bool(_EXPANSION.search(value or ""))


def credit_name(entity):
    """Return a complete MusicBrainz artist credit, including join phrases.

    Args:
        entity: MusicBrainz entity namespace used in the response envelope.
    """
    if entity.get("artist-credit-phrase"):
        return entity["artist-credit-phrase"]
    credits = entity.get("artist-credit") or []
    names = [artist_credit_name(credit) if isinstance(credit, dict) else credit for credit in credits]
    return "".join(name for name in names if name) if any(isinstance(c, str) for c in credits) else " & ".join(
        name for name in names if name
    )


def credit_names(entity):
    """Return the artist names without changing the display credit's join phrases."""
    return [name for credit in entity.get("artist-credit") or []
            if isinstance(credit, dict) and (name := artist_credit_name(credit))]


def same_credit(reported, canonical, names=()):
    """Compare the full credit or the same ordered artists without join phrases."""
    return same_words(reported, canonical) or same_words(reported, ", ".join(names))


def positive_number(value):
    """Parse MusicBrainz integer positions without coercing booleans or floats."""
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value) or None
    return None


def compatible_duration(reported, canonical):
    """Compare catalog lengths when both are known."""
    return reported is None or canonical is None or abs(reported - canonical) <= CATALOG_LENGTH_TOLERANCE_MS


@dataclass(frozen=True)
class Reference:
    """One release and its complete ordered MusicBrainz tracklist."""

    release_mbid: str
    tracklist: dict

    @classmethod
    def saved(cls, release_mbid, tracklist):
        """Reuse a validated stored reference if it has a release and usable list.

        Args:
            release_mbid: Canonical MusicBrainz release ID for the saved reference.
            tracklist: Saved ordered audio media and track positions.
        """
        if not public_mbid(release_mbid):
            return None
        try:
            track_positions(tracklist)
        except (ValueError, TypeError):
            return None
        return cls(release_mbid, tracklist)


@dataclass(frozen=True)
class WorkingReference:
    """A profile's working window and the reference pinned for its entire lifetime."""

    attempt_id: int
    window_start_us: int
    window_end_us: int
    reference: Reference


def _track(row):
    """Project one MusicBrainz track without changing its position or identity.

    Args:
        row: Provider or persisted record being projected.
    """
    recording = row.get("recording") or {}
    return {
        "position": positive_number(row.get("position")),
        "title": row.get("title") or recording.get("title"),
        "recording_title": recording.get("title"),
        "recording_disambiguation": recording.get("disambiguation") or "",
        "recording_mbid": public_mbid(recording.get("id")),
        "artist": credit_name(row) or credit_name(recording) or None,
        "artist_names": credit_names(row) or credit_names(recording),
        "duration_ms": positive_number(row.get("length")) or positive_number(recording.get("length")),
        "credits": _extract_recording_credits(recording),
    }


def reference_from_release(release):
    """Project every ordered audio medium and reject partial or inconsistent lists.

    Args:
        release: Full MusicBrainz release response with recordings and artist credits.

    Returns:
        A usable reference, or None when positions, titles or completeness fail validation.
    """
    if not release or not public_mbid(release.get("id")):
        return None
    mediums = release.get("medium-list") or []
    count = release.get("medium-count")
    if count is not None and positive_number(count) != len(mediums):
        return None
    disc_positions = [positive_number(medium.get("position")) for medium in mediums]
    if None in disc_positions or sorted(disc_positions) != list(range(1, len(mediums) + 1)):
        return None
    media = []
    for disc, medium in zip(disc_positions, mediums, strict=True):
        rows = medium.get("track-list")
        if not rows:
            # A documented data-only disc is not part of the eligible audio
            # program. Its disc number remains meaningful to later audio discs.
            if medium.get("data-track-list") and medium.get("track-count") in (None, 0, "0"):
                continue
            return None
        count = medium.get("track-count")
        if count is not None and positive_number(count) != len(rows):
            return None
        tracks = [_track(row) for row in rows]
        if any(track["position"] is None for track in tracks):
            return None
        tracks.sort(key=lambda track: track["position"])
        if [track["position"] for track in tracks] != list(range(1, len(tracks) + 1)):
            return None
        media.append({
            "position": disc, "format": medium.get("format"),
            "title": medium.get("title"), "tracks": tracks,
        })
    media.sort(key=lambda medium: medium["position"])
    count = release.get("medium-track-count")
    if count is not None and positive_number(count) != sum(len(medium["tracks"]) for medium in media):
        return None
    return Reference.saved(release["id"], {"media": media})


def repeated_formats(reference):
    """Detect a release that repeats an audio program in different formats."""
    programs = defaultdict(list)
    for medium in reference.tracklist["media"]:
        programs[medium.get("format")].extend(track.get("recording_mbid") for track in medium["tracks"])
    sequences = [tuple(program) for program in programs.values() if program and all(program)]
    return len(sequences) != len(set(sequences))


def _eligible(reference):
    return {position: track for position, track in track_positions(reference.tracklist).items()
            if track.get("eligible", True)}


@dataclass(frozen=True)
class SongEvidence:
    """Source-independent song values; a position alone carries no edition claim."""

    title: str
    artist: str
    duration_ms: int | None
    reported_position: tuple[int, int] | None
    recording_mbid: str | None = None


@dataclass(frozen=True)
class PositionMatch:
    """An eligible position with separate reference and source recording IDs.

    recording_mbid belongs to the reference; source_recording_mbid identifies
    the played source track when a cross-release correspondence was established.
    """

    position: tuple[int, int]
    method: str
    recording_mbid: str | None
    source_recording_mbid: str | None = None
    cross_release: bool = False
    basis: str | None = None


def _compatible_track(song, track, album_artist):
    title_matches = same_words(song.title, track["title"]) or same_words(song.title, track.get("recording_title"))
    return (title_matches and same_credit(song.artist, track.get("artist") or album_artist, track.get("artist_names", ()))
            and compatible_duration(song.duration_ms, track.get("duration_ms")))


def match_position(song, reference, *, album_artist, verified_position=None):
    """Apply verified position, unique recording, then compatible title precedence.

    Args:
        song: Validated track text, optional catalog length and chosen recording.
        reference: Release whose positions are eligible for this match.
        album_artist: Verified release-group credit used when track credit is missing.
        verified_position: Position reported for this exact MusicBrainz release.

    Returns:
        A single match, or None when evidence is missing, contradictory or ambiguous.
    """
    tracks = _eligible(reference)
    if verified_position is not None and verified_position in tracks:
        track = tracks[verified_position]
        recording = track.get("recording_mbid")
        if song.recording_mbid and recording:
            if song.recording_mbid == recording:
                return PositionMatch(verified_position, "position", recording)
        elif _compatible_track(song, track, album_artist):
            return PositionMatch(verified_position, "position", recording)
    if song.recording_mbid:
        matches = [position for position, track in tracks.items() if track.get("recording_mbid") == song.recording_mbid]
        if len(matches) == 1:
            return PositionMatch(matches[0], "recording", song.recording_mbid)
        if matches:
            return None
    matches = [(position, track) for position, track in tracks.items()
               if (not song.recording_mbid or not track.get("recording_mbid"))
               and _compatible_track(song, track, album_artist)]
    if len(matches) == 1:
        position, track = matches[0]
        return PositionMatch(position, "title", track.get("recording_mbid"))
    return None


# These qualifiers distinguish performances or edits even when track titles omit them.
_VARIANT = re.compile(
    r"\b(?:live|remix(?:ed)?|radio|clean|censored|censor|edit(?:ed)?|version|mix|"
    r"re[\s\-‐‑‒–—]?record(?:ed|ing)?|rerecord(?:ed|ing)?|acoustic|instrumental)\b", re.I
)


def _variant_base(title):
    """Remove only an explicit trailing variant qualifier for ambiguity detection.

    Args:
        title: Full catalog track or recording title.
    """
    title = title or ""
    suffix = re.search(r"\s*(?:\(([^()]*)\)|\[([^\[\]]*)\]|[-–—:]\s*([^\-–—:]+))\s*$", title)
    if suffix and _VARIANT.search(next(value for value in suffix.groups() if value is not None)):
        return full_words(title[:suffix.start()])
    # Unbracketed trailing qualifiers are also explicit; a leading word in a
    # title such as "Live Forever" is left intact.
    trailing = re.search(r"\s+(?:live|remix|radio edit|clean version|censored version|"
                         r"rerecorded|re-recorded|acoustic version|instrumental version)\s*$", title, re.I)
    return full_words(title[:trailing.start()] if trailing else title)


def _cross_release_compatible(first, second, album_artist):
    """Compare two actual catalog tracks without equating their recording IDs.

    Args:
        first: Identified source release track.
        second: Candidate reference release track.
        album_artist: Verified group credit used when track credits are absent.
    """
    if not same_words(first.get("title"), second.get("title")):
        return False
    if any(separator in (track.get(field) or "")
           for track in (first, second)
           for field in ("title", "recording_title", "recording_disambiguation")
           for separator in ("/", ";")):
        return False
    if not same_credit(first.get("artist") or album_artist, second.get("artist") or album_artist,
                       second.get("artist_names", ())):
        return False
    lengths = first.get("duration_ms"), second.get("duration_ms")
    if not all(lengths) or not compatible_duration(*lengths):
        return False
    return all(unqualified_track(track) for track in (first, second))


def unqualified_track(track):
    """Reject variants and snapshots lacking enough recording detail to check them."""
    if "recording_disambiguation" not in track or not track.get("recording_title"):
        return False
    if _VARIANT.search(track.get("recording_disambiguation") or ""):
        return False
    # Bare words in a song title (such as "Clean") are not version qualifiers.
    for value in (track.get("title"), track.get("recording_title")):
        qualifiers = re.findall(r"\(([^()]*)\)|\[([^\[\]]*)\]", value or "")
        if any(_VARIANT.search(part) for group in qualifiers for part in group if part):
            return False
        if _variant_base(value) != full_words(value):
            return False
    return True


def _plausible_counterpart(first, second, album_artist):
    """Retain competitors whose available evidence does not rule them out.

    Args:
        first: Source or reference catalog track.
        second: Track being compared against the candidate list.
        album_artist: Verified release-group artist credit.
    """
    return (same_words(first.get("title"), second.get("title"))
            and same_credit(first.get("artist") or album_artist, second.get("artist") or album_artist,
                            second.get("artist_names", ()))
            and compatible_duration(first.get("duration_ms"), second.get("duration_ms")))


def _cross_release_position(source_track, source, reference, album_artist):
    """Find a unique bidirectional correspondence between two release tracklists.

    Args:
        source_track: The independently identified source release track.
        source: Verified source release tracklist.
        reference: Standard release tracklist for this album.
        album_artist: Verified release-group artist credit.
    """
    candidates = [(position, track) for position, track in _eligible(reference).items()
                  if _cross_release_compatible(source_track, track, album_artist)]
    if len(candidates) != 1:
        return None
    position, target = candidates[0]
    source_id, target_id = source_track.get("recording_mbid"), target.get("recording_mbid")
    if not source_id or not target_id or source_id == target_id:
        return None
    if (sum(track.get("recording_mbid") == source_id for track in _eligible(source).values()) != 1
            or sum(track.get("recording_mbid") == target_id for track in _eligible(reference).values()) != 1):
        return None
    if sum(_plausible_counterpart(source_track, track, album_artist)
           for track in _eligible(reference).values()) != 1:
        return None
    reverse = [track for track in _eligible(source).values()
               if _plausible_counterpart(track, target, album_artist)]
    if len(reverse) != 1:
        return None
    return PositionMatch(position, "title", target.get("recording_mbid"),
                         source_track.get("recording_mbid"), True)


def _component_title(first, second):
    """Check whether either catalog title lists the other as an individual song.

    Args:
        first: Identified source track or candidate standard track.
        second: Track at the position being compared in the other release.
    """
    for whole, part in ((first["title"], second["title"]), (second["title"], first["title"])):
        components = re.split(r"[/;]", whole)
        if len(components) > 1 and any(same_words(item, part) for item in components):
            return True
    return False


_CLOSE_LENGTH_MS = 1000
_LIVE = re.compile(r"(.+?)\s+[-–—]\s+(live (?:at|in) (.+))", re.I)
_REMASTER = re.compile(r"(.+?)\s+[-–—]\s+(?:\d{4} )?remaster(?:ed)?(?: \d{4})?", re.I)
_FEATURE = re.compile(r"(.+?)\s+\((?:feat\.?|ft\.?|featuring)\s+([^()]+)\)", re.I)


def _shared_credit(artist, track, album_artist, tracks):
    """Allow a solo vs joint album credit only when the pairing recurs."""
    names = track.get("artist_names") or []
    if not names or not same_words(names[0], album_artist):
        return False
    if (len(names) == 2 and same_words(artist, album_artist)
            and same_words(track.get("artist"), " & ".join(names))):
        joint = ", ".join(names)
    elif len(names) == 1:
        joint = artist
    else:
        return False
    recordings = set()
    for other in tracks.values():
        pair = other.get("artist_names") or []
        if (len(pair) == 2 and same_words(pair[0], album_artist)
                and same_words(joint, ", ".join(pair))
                and same_words(other.get("artist"), " & ".join(pair))
                and other.get("recording_mbid")):
            recordings.add(other["recording_mbid"])
    return len(recordings) >= 2


def _edition_basis(song, track, album_artist, album_title, tracks):
    """Explain a narrow difference at a corroborated source slot."""
    names = track.get("artist_names") or []
    credit = same_credit(song.artist, track.get("artist") or album_artist, names)
    if not credit:
        if (same_words(song.title, track["title"])
                and abs(song.duration_ms - track["duration_ms"]) <= _CLOSE_LENGTH_MS
                and _shared_credit(song.artist, track, album_artist, tracks)):
            return "shared_album_credit"
        return None
    live = _LIVE.fullmatch(song.title)
    note = full_words(track.get("recording_disambiguation"))
    if (live and same_words(live[1], track["title"]) and same_words(live[2], album_title)
            and "live" in note.split() and f" {full_words(live[3])} " in f" {note} "):
        return "live_album_suffix"
    remaster = _REMASTER.fullmatch(song.title)
    if remaster and same_words(remaster[1], track["title"]):
        return "remaster_suffix"
    feature = _FEATURE.fullmatch(song.title)
    if feature and len(names) > 1 and same_words(feature[1], track["title"]):
        guests = names[1:]
        joined = ", ".join(guests[:-1]) + " & " + guests[-1] if len(guests) > 1 else guests[0]
        if same_words(feature[2], joined) or same_words(feature[2], ", ".join(guests)):
            return "featured_credit"
    return None


def _edition_position(song, source, reference, album_artist, album_title):
    """Only bridge an exact reported slot to the same unique recording."""
    if not song.title or not song.reported_position or song.recording_mbid or not song.duration_ms:
        return None
    tracks = _eligible(source)
    track = tracks.get(song.reported_position)
    if not track or not track.get("duration_ms") or not compatible_duration(song.duration_ms, track["duration_ms"]):
        return None
    recording = track.get("recording_mbid")
    if not recording:
        return None
    basis = _edition_basis(song, track, album_artist, album_title, tracks)
    if not basis:
        return None
    targets = [(pos, t) for pos, t in _eligible(reference).items() if t.get("recording_mbid") == recording]
    if len(targets) != 1 or _component_title(track, targets[0][1]):
        return None
    return PositionMatch(targets[0][0], "recording", recording, basis=basis)


def _full_length_position(song, reference, album_artist):
    """Use a unique full-length cut only when title, slot, credit and length agree."""
    if not song.title or not song.reported_position or song.recording_mbid or not song.duration_ms:
        return None
    tracks = _eligible(reference)
    track = tracks.get(song.reported_position)
    if (not track or not track.get("recording_mbid") or not track.get("duration_ms")
            or abs(song.duration_ms - track["duration_ms"]) > _CLOSE_LENGTH_MS
            or not same_credit(song.artist, track.get("artist") or album_artist, track.get("artist_names", ()))
            or not track["title"].casefold().endswith(" (full length)")
            or not same_words(song.title + " (full length)", track["title"])):
        return None
    # Exact lookup can also abstain because several other slots matched.
    for other in tracks.values():
        if other is not track and (same_words(other["title"], track["title"])
                                   or other.get("recording_mbid") == track["recording_mbid"]
                                   or _compatible_track(song, other, album_artist)):
            return None
    return PositionMatch(song.reported_position, "title", track["recording_mbid"], basis="full_length")


def standard_position(song, reference, source, *, album_artist, verified_same_group=False, album_title=None):
    """Match to the standard list or recognize a documented non-crediting bonus.

    Args:
        song: Submitted song evidence with the selected recording identity.
        reference: Shared standard reference or its pinned attempt snapshot.
        album_title: Verified album title for corroborating a concert label.
        source: Track evidence from the uniquely verified release of the report.
        album_artist: Verified group credit used if a track lacks its own credit.
        verified_same_group: Caller verified both releases belong to the selected group.

    Returns:
        (Position match or None, whether a source track is confirmed outside the standard).
    """
    if not source:
        exact = match_position(song, reference, album_artist=album_artist)
        return exact or _full_length_position(song, reference, album_artist), False

    source_match = match_position(song, source, album_artist=album_artist, verified_position=song.reported_position)
    if not source_match:
        if verified_same_group:
            return _edition_position(song, source, reference, album_artist, album_title), False
        return None, False

    confirmed_song = replace(song, recording_mbid=source_match.recording_mbid or song.recording_mbid)
    verified_position = (source_match.position if source_match.method == "position"
                         and source.release_mbid == reference.release_mbid else None)
    match = match_position(confirmed_song, reference, album_artist=album_artist, verified_position=verified_position)
    source_track = _eligible(source)[source_match.position]
    if match:
        target_track = _eligible(reference)[match.position]
        if source.release_mbid != reference.release_mbid and _component_title(source_track, target_track):
            return None, False
        return match, False

    if verified_same_group and source.release_mbid != reference.release_mbid:
        match = _cross_release_position(source_track, source, reference, album_artist)
        if match:
            return match, False

    # A duplicate or otherwise plausible standard position still needs evidence
    # to disambiguate. Only a corroborated track outside that list is a bonus.
    plausible = any(
        (confirmed_song.recording_mbid and track.get("recording_mbid") == confirmed_song.recording_mbid)
        or (bool(_variant_base(source_track.get("title")))
            and _variant_base(source_track.get("title")) == _variant_base(track.get("title")))
        or _compatible_track(song, track, album_artist)
        or _component_title(source_track, track)
        for track in _eligible(reference).values()
    )
    return None, not plausible
