"""Score supplied MusicBrainz release groups and editions."""

import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz
from unidecode import unidecode

from .records import artist_credit_name

STRONG_RELEASE_GROUP_TITLE_SCORE = 90
STRONG_RELEASE_GROUP_ARTIST_SCORE = 85
STRONG_RELEASE_GROUP_SCORE = 75

SECONDARY_TYPE_PENALTIES = {
    "live": -18,
    "compilation": -16,
    "remix": -18,
    "dj-mix": -14,
    "mixtape/street": -10,
    "mixtape": -10,
}

VARIANT_KEYWORDS = {
    "live": {"live"},
    "compilation": {"compilation", "greatest", "hits", "best", "anthology"},
    "remix": {"remix", "remixes"},
    "soundtrack": {"soundtrack", "ost"},
}


@dataclass
class ReleaseGroupCandidate:
    release_group: dict
    score: float
    title_score: float
    artist_score: float
    musicbrainz_score: float
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def normalize(text: str) -> str:
    text = unidecode(str(text or "").lower())
    text = text.replace("&", "and")
    text = re.sub(r"\(.*?deluxe.*?\)", "", text)
    text = re.sub(r"\(.*?remaster.*?\)", "", text)
    text = re.sub(r"\(.*?anniversary.*?\)", "", text)
    text = re.sub(r"[^\w\s]", "", text)
    return text.strip()


def _search_normalize(text: str) -> str:
    normalized = normalize(text)
    if normalized:
        return normalized
    raw = str(text or "").lower().strip()
    return unidecode(raw).strip() or raw


def _artist_credit_display(artist_credit: list | None) -> str:
    names = []
    for credit in artist_credit or []:
        if not isinstance(credit, dict):
            continue
        name = artist_credit_name(credit)
        if name:
            names.append(name)
    return " ".join(names)


def _musicbrainz_search_score(candidate: dict) -> float:
    raw_score = candidate.get("ext:score", candidate.get("score", 0))
    try:
        return float(raw_score or 0)
    except (TypeError, ValueError):
        return 0


def clamp_score(value: float, low: float = 0, high: float = 100) -> float:
    return max(low, min(high, value))


def _requested_variant_flags(album: str) -> set[str]:
    normalized = unidecode(str(album or "").lower())
    flags = set()
    for variant, keywords in VARIANT_KEYWORDS.items():
        if any(keyword in normalized for keyword in keywords):
            flags.add(variant)
    return flags


def _title_match_score(candidate_title: str, requested_album: str) -> tuple[float, list[str], list[str]]:
    candidate_normalized = _search_normalize(candidate_title)
    requested_normalized = _search_normalize(requested_album)
    reasons: list[str] = []
    warnings: list[str] = []
    if not candidate_normalized or not requested_normalized:
        return 0, reasons, ["Missing title text for comparison."]

    candidate_tokens = set(candidate_normalized.split())
    requested_tokens = set(requested_normalized.split())
    if candidate_normalized == requested_normalized:
        reasons.append("Exact normalized album title match.")
        return 100, reasons, warnings

    ratio = fuzz.ratio(candidate_normalized, requested_normalized)
    token_sort = fuzz.token_sort_ratio(candidate_normalized, requested_normalized)
    token_set = fuzz.token_set_ratio(candidate_normalized, requested_normalized)
    score = max(ratio, token_sort * 0.95, token_set * 0.9)

    if requested_tokens and requested_tokens < candidate_tokens:
        score = min(score, 86)
        warnings.append("Candidate title has extra words beyond the requested album title.")
    elif candidate_tokens and candidate_tokens < requested_tokens:
        score = min(score, 92)
        warnings.append("Candidate title is a subset of the requested album title.")

    return clamp_score(score), reasons, warnings


def _release_group_title_values(candidate: dict) -> list[tuple[str, str]]:
    values = []
    if candidate.get("title"):
        values.append(("title", candidate["title"]))
    if candidate.get("disambiguation"):
        values.append(("disambiguation", candidate["disambiguation"]))
    for alias in candidate.get("alias-list") or []:
        if not isinstance(alias, dict):
            continue
        alias_value = alias.get("alias") or alias.get("sort-name")
        if alias_value:
            values.append(("alias", alias_value))

    deduped = []
    seen = set()
    for source, value in values:
        key = (source, str(value).casefold())
        if key in seen:
            continue
        seen.add(key)
        deduped.append((source, str(value)))
    return deduped


def _release_group_title_match_score(
    candidate: dict,
    requested_album: str,
) -> tuple[float, list[str], list[str]]:
    best_score = 0
    best_reasons: list[str] = []
    best_warnings: list[str] = ["Missing title text for comparison."]
    best_source = None
    source_labels = {
        "title": "MusicBrainz title",
        "disambiguation": "MusicBrainz disambiguation",
        "alias": "MusicBrainz alias",
    }

    for source, value in _release_group_title_values(candidate):
        score, reasons, warnings = _title_match_score(value, requested_album)
        if score > best_score:
            best_score = score
            best_reasons = reasons
            best_warnings = warnings
            best_source = source

    if best_source and best_score >= STRONG_RELEASE_GROUP_TITLE_SCORE:
        best_reasons = best_reasons + [
            f"Matched album title via {source_labels[best_source]}."
        ]

    return best_score, best_reasons, best_warnings


def _secondary_types(candidate: dict) -> list[str]:
    values = candidate.get("secondary-type-list") or candidate.get("secondary-types") or []
    return [str(value).strip().casefold() for value in values if str(value).strip()]


def _primary_type(candidate: dict) -> str:
    return str(candidate.get("primary-type") or candidate.get("primary_type") or "").strip().casefold()


def _score_release_group(candidate: dict, artist: str, album: str) -> ReleaseGroupCandidate:
    """Combine artist/title similarity with provider rank and release-group type.

    Args:
        candidate: A MusicBrainz release group with search and classification data.
        artist: Requested album artist.
        album: Requested album title.
    """
    candidate_artist = _artist_credit_display(candidate.get("artist-credit"))
    title_score, reasons, warnings = _release_group_title_match_score(candidate, album)
    artist_score = fuzz.token_set_ratio(
        _search_normalize(candidate_artist),
        _search_normalize(artist),
    )
    mb_score = _musicbrainz_search_score(candidate)
    primary_type = _primary_type(candidate)
    secondaries = _secondary_types(candidate)
    requested_variants = _requested_variant_flags(album)

    type_bonus = 0
    if primary_type == "album":
        type_bonus += 8
        reasons.append("Release group primary type is Album.")
    elif primary_type == "ep":
        type_bonus -= 12
        warnings.append("Release group primary type is EP.")
    elif primary_type == "single":
        # A title track may match the requested album title exactly.
        type_bonus -= 28
        warnings.append("Release group primary type is Single.")
    elif primary_type:
        type_bonus -= 18
        warnings.append(f"Release group primary type is {candidate.get('primary-type')}.")

    secondary_adjustment = 0
    for secondary in secondaries:
        if secondary == "soundtrack":
            if title_score >= 94 and artist_score >= 85:
                reasons.append("Soundtrack secondary type allowed for strong artist/title match.")
            elif "soundtrack" not in requested_variants:
                secondary_adjustment -= 8
                warnings.append("Soundtrack secondary type without strong match.")
            continue
        penalty = SECONDARY_TYPE_PENALTIES.get(secondary, 0)
        if penalty and secondary not in requested_variants:
            secondary_adjustment += penalty
            warnings.append(f"Deprioritized {secondary} secondary type.")

    if candidate.get("first-release-date"):
        type_bonus += 2

    score = (
        title_score * 0.48
        + artist_score * 0.28
        + mb_score * 0.14
        + type_bonus
        + secondary_adjustment
    )
    score = clamp_score(score)
    if artist_score < 75:
        warnings.append("Artist match is below normal automatic confidence.")
    if title_score < 75:
        warnings.append("Album title match is below normal automatic confidence.")

    return ReleaseGroupCandidate(
        release_group=candidate,
        score=score,
        title_score=title_score,
        artist_score=artist_score,
        musicbrainz_score=mb_score,
        reasons=reasons,
        warnings=warnings,
    )


def rank_release_groups(candidates: list[dict], artist: str, album: str) -> list[ReleaseGroupCandidate]:
    """Order release groups by match strength and stable tie breakers.

    Args:
        candidates: MusicBrainz release group search results.
        artist: Requested album artist.
        album: Requested album title.
    """
    scored = [
        _score_release_group(candidate, artist, album)
        for candidate in candidates
    ]
    return sorted(
        scored,
        key=lambda item: (
            -item.score,
            -item.title_score,
            -item.musicbrainz_score,
            item.release_group.get("first-release-date") or "9999-99-99",
        ),
    )


def has_strong_release_group_candidate(ranked_groups: list[ReleaseGroupCandidate]) -> bool:
    return any(
        _primary_type(candidate.release_group) == "album"
        and candidate.title_score >= STRONG_RELEASE_GROUP_TITLE_SCORE
        and candidate.artist_score >= STRONG_RELEASE_GROUP_ARTIST_SCORE
        and candidate.score >= STRONG_RELEASE_GROUP_SCORE
        for candidate in ranked_groups
    )


def release_track_count(release):
    track_count = 0
    for medium in release.get("medium-list", []):
        track_count += int(medium.get("track-count") or 0)
    return track_count


def release_date_sort_value(release):
    return release.get("date") or "9999-99-99"


def release_relation_count(release):
    total = len(release.get("artist-relation-list", []))

    for medium in release.get("medium-list", []):
        for track in medium.get("track-list", []):
            recording = track.get("recording") or {}
            total += len(recording.get("artist-relation-list", []))
            for work_relation in recording.get("work-relation-list", []):
                work = work_relation.get("work", {})
                total += len(work.get("artist-relation-list", []))

    return total


def _release_media_formats(release: dict) -> list[str]:
    return [
        medium.get("format", "").lower()
        for medium in release.get("medium-list", [])
        if medium.get("format")
    ]


def score_release_summary(summary: dict, album_title: str) -> float:
    title_score, _, _ = _title_match_score(summary.get("title", ""), album_title)
    media_formats = _release_media_formats(summary)
    score = title_score * 0.5
    if summary.get("status") == "Official":
        score += 18
    if summary.get("date"):
        score += 8
    if summary.get("country") in {"US", "GB", "XW"}:
        score += 3
    if release_track_count(summary) > 0:
        score += 8
    if any("digital" in media_format for media_format in media_formats):
        score += 3
    if any(media_format == "cd" for media_format in media_formats):
        score += 2
    return clamp_score(score, 0, 120)


def score_full_release(
    release: dict,
    summary: dict,
    release_group: dict,
    image_url: str | None,
) -> tuple[float, list[str], list[str]]:
    reasons: list[str] = []
    warnings: list[str] = []
    album_title = release_group.get("title", "")
    title_score, title_reasons, title_warnings = _title_match_score(
        release.get("title") or summary.get("title", ""),
        album_title,
    )
    reasons.extend(title_reasons)
    warnings.extend(title_warnings)

    track_count = release_track_count(release)
    media_formats = _release_media_formats(release)
    score = title_score * 0.38
    if release.get("status") == "Official" or summary.get("status") == "Official":
        score += 16
        reasons.append("Release status is Official.")
    if track_count > 0:
        score += 18
        reasons.append(f"Release has {track_count} tracks.")
    else:
        warnings.append("Release has no track count.")
    if release.get("label-info-list"):
        score += 7
    if release.get("date"):
        score += 7
    if image_url:
        score += 5
    if release.get("country") in {"US", "GB", "XW"}:
        score += 3
    if any("digital" in media_format for media_format in media_formats):
        score += 3
    if any(media_format == "cd" for media_format in media_formats):
        score += 2
    score += min(release_relation_count(release), 10)
    return clamp_score(score), reasons, warnings
