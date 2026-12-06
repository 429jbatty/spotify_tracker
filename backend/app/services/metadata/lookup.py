"""Resolve full MusicBrainz metadata for manual album creation."""

from dataclasses import dataclass, replace

import structlog

from backend.app.clients import musicbrainz as mb

from .records import build_album_record
from .scoring import (
    ReleaseGroupCandidate,
    clamp_score,
    has_strong_release_group_candidate,
    rank_release_groups,
    release_date_sort_value,
    score_full_release,
    score_release_summary,
)

metadata_logger = structlog.get_logger(__name__)

MATCH_ALGORITHM_VERSION = "musicbrainz-resolver-v2"
CANONICAL_AUTO_APPLY_CONFIDENCE = 70
RELEASE_GROUP_SEARCH_LIMIT = 25
MAX_RELEASE_GROUPS_TO_EVALUATE = 6
MAX_FULL_RELEASES_TO_LOAD = 18
MAX_RELEASES_PER_GROUP = 4


@dataclass
class ReleaseCandidate:
    release_group: dict
    release: dict
    image_url: str | None
    release_group_score: ReleaseGroupCandidate
    release_score: float
    confidence: int
    reasons: list[str]
    warnings: list[str]


def _merge_release_groups(primary: list[dict], fallback: list[dict]) -> list[dict]:
    merged = []
    seen = set()
    for candidate in primary + fallback:
        candidate_id = candidate.get("id")
        key = candidate_id or id(candidate)
        if key in seen:
            continue
        seen.add(key)
        merged.append(candidate)
    return merged


def _has_tracklist(release: dict) -> bool:
    return any(
        track.get("title") or (track.get("recording") or {}).get("title")
        for medium in release.get("medium-list", [])
        for track in medium.get("track-list", [])
    )


def _safe_cover_art_url(release_mbid: str, release_group_mbid: str | None = None):
    try:
        return mb.get_cover_art_url(release_mbid, release_group_mbid)
    except mb.NetworkError:
        # The client logs the exhausted request; this caller supplies the fallback.
        return None


def _select_release_candidates(
    release_group_score: ReleaseGroupCandidate,
    *,
    remaining_full_release_budget: int,
) -> list[ReleaseCandidate]:
    """Load and score releases from one ranked group within the lookup budget.

    Args:
        release_group_score: The group's identity and artist/title match scores.
        remaining_full_release_budget: Number of additional full releases allowed.
    """
    release_group = release_group_score.release_group
    release_summaries = mb.get_releases_for_group(release_group["id"])

    official_summaries = [
        release for release in release_summaries if release.get("status") == "Official"
    ]
    summaries = official_summaries or release_summaries
    summaries = sorted(
        summaries,
        key=lambda summary: (
            -score_release_summary(summary, release_group.get("title", "")),
            release_date_sort_value(summary),
        ),
    )[: min(MAX_RELEASES_PER_GROUP, remaining_full_release_budget)]

    candidates: list[ReleaseCandidate] = []
    for summary in summaries:
        full_release = mb.get_release_by_id(summary["id"])
        if not full_release:
            continue
        image_url = _safe_cover_art_url(full_release["id"], release_group["id"])
        release_score, release_reasons, release_warnings = score_full_release(
            full_release,
            summary,
            release_group,
            image_url,
        )
        confidence = round(
            clamp_score(release_group_score.score * 0.72 + release_score * 0.28)
        )
        reasons = release_group_score.reasons + release_reasons
        warnings = release_group_score.warnings + release_warnings
        if not _has_tracklist(full_release):
            warnings.append("Selected release has no usable tracklist.")
        candidates.append(
            ReleaseCandidate(
                release_group=release_group,
                release=full_release,
                image_url=image_url,
                release_group_score=release_group_score,
                release_score=release_score,
                confidence=confidence,
                reasons=reasons,
                warnings=warnings,
            )
        )
    return candidates


def resolve_musicbrainz_candidate(artist: str, album: str) -> ReleaseCandidate | None:
    """Find the best release candidate through bounded artist/title search.

    Args:
        artist: Album artist supplied by the caller.
        album: Album title supplied by the caller.
    """
    candidates = mb.search_release_groups(
        artist,
        album,
        limit=RELEASE_GROUP_SEARCH_LIMIT,
    )
    ranked_groups = rank_release_groups(candidates, artist, album)
    if not has_strong_release_group_candidate(ranked_groups):
        fallback_candidates = mb.search_release_groups_by_title(
            artist,
            album,
            limit=RELEASE_GROUP_SEARCH_LIMIT,
        )
        if fallback_candidates:
            candidates = _merge_release_groups(candidates, fallback_candidates)
            ranked_groups = rank_release_groups(candidates, artist, album)
    release_candidates: list[ReleaseCandidate] = []
    full_releases_loaded = 0
    for release_group_score in ranked_groups[:MAX_RELEASE_GROUPS_TO_EVALUATE]:
        remaining = MAX_FULL_RELEASES_TO_LOAD - full_releases_loaded
        if remaining <= 0:
            break
        best_release_group = (
            mb.get_release_group_by_id(release_group_score.release_group["id"])
            or release_group_score.release_group
        )
        refreshed_group_score = replace(release_group_score, release_group=best_release_group)
        group_release_candidates = _select_release_candidates(
            refreshed_group_score,
            remaining_full_release_budget=remaining,
        )
        full_releases_loaded += len(group_release_candidates)
        release_candidates.extend(group_release_candidates)

    usable = [candidate for candidate in release_candidates if _has_tracklist(candidate.release)]
    return min(
        usable or release_candidates,
        key=lambda candidate: (
            -candidate.confidence,
            -candidate.release_group_score.title_score,
            -candidate.release_score,
            release_date_sort_value(candidate.release),
        ),
        default=None,
    )


def resolve_spotify_candidate(spotify_url: str) -> ReleaseCandidate | None:
    release = mb.search_release_by_spotify_url(spotify_url)
    if not release:
        return None
    release_group = release["release-group"]
    best_release_group = mb.get_release_group_by_id(release_group["id"]) or release_group
    full_release = mb.get_release_by_id(release["id"])
    if not full_release:
        return None
    image_url = _safe_cover_art_url(release["id"], best_release_group["id"])
    group_score = ReleaseGroupCandidate(
        release_group=best_release_group,
        score=100,
        title_score=100,
        artist_score=100,
        musicbrainz_score=100,
        reasons=["Matched directly by Spotify URL relationship."],
        warnings=[],
    )
    return ReleaseCandidate(
        release_group=best_release_group,
        release=full_release,
        image_url=image_url,
        release_group_score=group_score,
        release_score=100,
        confidence=100,
        reasons=group_score.reasons + ["Selected release from Spotify URL match."],
        warnings=[],
    )


def match_diagnostics(candidate: ReleaseCandidate) -> dict:
    """Describe the selected release and why it ranked highest.

    Args:
        candidate: The selected MusicBrainz release and its match evidence.
    """
    return {
        "algorithm_version": MATCH_ALGORITHM_VERSION,
        "lookup_intent": "canonical",
        "confidence": candidate.confidence,
        "release_group_score": round(candidate.release_group_score.score, 2),
        "release_score": round(candidate.release_score, 2),
        "selected_release_group_mbid": candidate.release_group.get("id"),
        "selected_release_mbid": candidate.release.get("id"),
        "reasons": list(dict.fromkeys(candidate.reasons))[:8],
        "warnings": list(dict.fromkeys(candidate.warnings))[:8],
    }


def get_album_metadata(artist: str, album: str, spotify_url: str | None = None) -> dict:
    """Build a full album record from a Spotify URL match or artist/title search.

    Args:
        artist: Album artist supplied by the caller.
        album: Album title supplied by the caller.
        spotify_url: Optional Spotify album URL used for direct MusicBrainz lookup.

    Returns:
        The album record with match diagnostics, or an empty dict on a miss.
    """
    candidate = resolve_spotify_candidate(spotify_url) if spotify_url else None
    source = "spotify_url" if candidate is not None else "musicbrainz_search"
    if candidate is None:
        candidate = resolve_musicbrainz_candidate(artist, album)

    record = {}
    details = {
        "source": source,
        "outcome": "no_match" if candidate is None else "matched",
        "intent": "canonical",
        "album_artist": artist,
        "album_title": album,
    }
    if candidate is not None:
        record = build_album_record(candidate.release_group, candidate.release, candidate.image_url)
        record["_musicbrainz_match"] = match_diagnostics(candidate)
        details["confidence"] = candidate.confidence

    metadata_logger.info("metadata_lookup_completed", **details)
    return record
