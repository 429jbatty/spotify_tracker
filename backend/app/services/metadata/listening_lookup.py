"""Resolve a reported album context against one standard MusicBrainz reference."""

from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import re

from backend.app.clients import musicbrainz as mb
from backend.app.observability import count, cache_lookup
from backend.app.database.repositories.listening_catalog_repository import CacheCandidate
from backend.app.services.listening.plays import stable_key

from .lastfm_position import lastfm_position
from .reference import (
    PositionMatch, Reference, WorkingReference, base_album_title, credit_name, credit_names, expansion_label,
    full_words, match_position, public_mbid, reference_from_release, repeated_formats,
    same_credit, same_words, standard_position,
)
from .reference_order import representative_order, unsuitable_video_program
from .scoring import (
    STRONG_RELEASE_GROUP_ARTIST_SCORE, STRONG_RELEASE_GROUP_SCORE,
    STRONG_RELEASE_GROUP_TITLE_SCORE, rank_release_groups,
)

# Limit the number of remote calls per dispatch, including failed attempts.
REMOTE_CALL_LIMIT = 24
SOURCE_TRACKLIST_TTL_US = 30 * 86_400_000_000
# Bound progress through official reference candidates without fetching every release.
REFERENCE_FETCH_LIMIT = 6
# Stop when a local title query may have omitted competing identities.
LOCAL_TITLE_LIMIT = 12
# A fuzzy score cannot erase a distinct performance or mix qualifier.
_PERFORMANCE_VARIANTS = (
    re.compile(r"\blive\b"),
    re.compile(r"\bremix(?:es|ed)?\b"),
    re.compile(r"\b(?:re\s?record(?:ed|ing|ings)?|taylor s version)\b"),
)


class LookupDeferred(RuntimeError):
    """Retryable evidence shortage, independent of a completed negative lookup."""


class IdentityConflict(ValueError):
    """Verified or supplied album claims disagree."""


class BatchBudget:
    """Coalesce provider calls, including failures, within one resolution pass."""

    def __init__(self, limit=REMOTE_CALL_LIMIT, *, allow_503_recovery=False):
        self.allow_503_recovery = allow_503_recovery
        self.remaining = limit
        self.results = {}
        self.cooling_down = False

    def attempted(self, operation, *args):
        """Whether this pass spent a request slot on the given positional lookup."""
        return (operation, args, ()) in self.results

    def completed(self, operation, *args):
        """Check for provider evidence already returned without an error in this pass."""
        key = operation, args, ()
        return key in self.results and not isinstance(self.results[key], mb.MetadataUnavailable)

    def fetch(self, operation, *args, **kwargs):
        """Count one distinct outbound attempt and replay its result within the pass.

        Args:
            operation: Provider callable to invoke once for this argument combination.
            args: Positional arguments forming part of the request memo key.
            kwargs: Keyword arguments forming part of the request memo key.
        """
        key = operation, args, tuple(sorted(kwargs.items()))
        if key not in self.results:
            if self.cooling_down:
                raise LookupDeferred("provider_cooldown")
            if not self.remaining:
                count("metadata_budget_deferred_count")
                raise LookupDeferred("batch_budget")
            self.remaining -= 1
            count("metadata_budget_used_count")
            cache_lookup("provider_pass_memo", "miss")
            try:
                value = operation(*args, **kwargs)
            except mb.MetadataUnavailable as exc:
                if self.allow_503_recovery and isinstance(exc, mb.TemporaryThrottle):
                    # Keep the failure memoized. Only a distinct lookup can use the next slot.
                    self.allow_503_recovery = False
                else:
                    self.cooling_down = isinstance(exc, mb.ProviderOutage)
                value = exc
            self.results[key] = value
        else:
            cache_lookup("provider_pass_memo", "memo_hit")
        result = self.results[key]
        if isinstance(result, mb.MetadataUnavailable):
            raise result
        return result


@dataclass(frozen=True)
class AlbumContext:
    """Album evidence from a validated event and its immutable original envelope."""

    title: str | None
    artist: str
    explicit_artist: bool = False
    group_mbid: str | None = None
    release_mbids: tuple[str, ...] = ()
    spotify_album: str | None = None
    lastfm_release_mbid: str | None = None


@dataclass(frozen=True)
class CacheWrite:
    """A typed candidate, verified association or complete miss for shared reuse."""

    kind: str
    key: bytes
    status: str
    candidates: tuple[CacheCandidate, ...] = ()
    release_mbid: str | None = None


@dataclass(frozen=True)
class AlbumSelection:
    """One verified group and the result of matching its standard or pinned list."""

    group: dict
    basis: str
    default: Reference | None = None
    default_release: dict | None = None
    working: WorkingReference | None = None
    source_release_mbid: str | None = None
    position: PositionMatch | None = None
    known_bonus: bool = False
    unavailable_reason: str | None = None

    @property
    def reference(self):
        """Return the fixed standard list used for this play."""
        return self.working.reference if self.working else self.default


@dataclass(frozen=True)
class SourceRelease:
    """Verified source release membership and its track evidence, when usable."""

    mbid: str
    group_mbid: str | None
    reference: Reference | None


def _group_title(group, title):
    aliases = [alias.get("alias") for alias in group.get("alias-list", [])]
    return any(same_words(title, candidate) for candidate in [group.get("title"), *aliases])


def _compilation(group):
    return "Compilation" in group.get("secondary-type-list", []) or same_words(credit_name(group), "Various Artists")


def _canonical_group(group):
    if not group or not public_mbid(group.get("id")) or not group.get("title") or not credit_name(group):
        raise mb.MetadataUnavailable("Missing MusicBrainz group identity")
    return group


def _release_group_id(release):
    return public_mbid((release.get("release-group") or {}).get("id")) if release else None


def _variant_flags(title):
    return tuple(bool(pattern.search(full_words(title))) for pattern in _PERFORMANCE_VARIANTS)


def _ranked_context(groups, context, *, vetted=False, exact_only=False):
    """Rank exact album titles and aliases ahead of normalized or fuzzy matches.

    Args:
        groups: MusicBrainz release-group candidates to rank.
        context: Reported or safely normalized title and album artist.
        vetted: Whether candidates were previously gated on the provider score.
        exact_only: Check the complete reported title before trying a marketing base.
    """
    ranked = rank_release_groups(groups, context.artist, context.title)
    exact, fuzzy = [], []
    for candidate in ranked:
        group = _canonical_group(candidate.release_group)
        same_artist = same_credit(context.artist, credit_name(group), credit_names(group))
        compilation_track_artist = not context.explicit_artist and _compilation(group)
        if _group_title(group, context.title) and (same_artist or compilation_track_artist):
            exact.append(group)
        elif (not exact_only and _variant_flags(context.title) == _variant_flags(group["title"])
              and candidate.title_score >= STRONG_RELEASE_GROUP_TITLE_SCORE
              and candidate.artist_score >= STRONG_RELEASE_GROUP_ARTIST_SCORE
              and (vetted or candidate.score >= STRONG_RELEASE_GROUP_SCORE)):
            fuzzy.append(group)
    return exact or fuzzy


def _context_candidates(groups, context, *, vetted=False):
    """Try the full reported title and aliases before a marketing base title.

    Args:
        groups: Candidate MusicBrainz groups from local or provider evidence.
        context: Original album text, credit and verified identifier claims.
        vetted: Whether provider candidates already passed the combined score gate.
    """
    base = base_album_title(context.title)
    if base != context.title:
        exact = _ranked_context(groups, context, exact_only=True)
        return exact or _ranked_context(groups, replace(context, title=base), vetted=vetted)
    return _ranked_context(groups, context, vetted=vetted)


def _plain_identity(group, primary):
    """Identify a plain group only when its complete canonical credit has IDs.

    Args:
        group: A canonical MusicBrainz release-group detail.
        primary: Required primary type for this collision rule.
    """
    if group.get("primary-type") != primary or group.get("secondary-type-list"):
        return None
    credit = group.get("artist-credit") or []
    artists = [part for part in credit if isinstance(part, dict)]
    ids = tuple(public_mbid((part.get("artist") or {}).get("id")) for part in artists)
    if not ids or not all(ids):
        return None
    return full_words(group.get("title") or ""), full_words(credit_name(group)), ids


def _expanded_release(group, release):
    title = release.get("title") or ""
    base = base_album_title(title)
    return expansion_label(release.get("disambiguation")) or (
        base != title and not _group_title(group, title) and expansion_label(title[len(base):])
    )


class ListeningAlbumLookup:
    """Verify album identity before choosing a completion reference."""

    def __init__(self, catalog, budget, now_us):
        """Compose a snapshot reader and provider work budget for one pass.

        Args:
            catalog: Callable reading and recording the named local catalog facts.
            budget: Shared per-run outbound request budget and result memo.
            now_us: UTC microseconds for cache expiry checks.
        """
        self.catalog = catalog
        self.budget = budget
        self.now_us = now_us
        self.reference_scan = {}
        self.saved_source_mbid = None
        self.source_write = None
        self.tracklist_hits = set()
        self.tracklist_checks = set()

    def report_tracklist_reuse(self):
        """Count one lookup per edition, excluding deferred work and same-pass reuse."""
        for mbid in self.tracklist_checks:
            if self.budget.attempted(mb.album_release, mbid):
                cache_lookup("release_tracklist", "miss")
            elif mbid in self.tracklist_hits:
                cache_lookup("release_tracklist", "hit")

    def _group(self, mbid):
        return _canonical_group(self.budget.fetch(mb.album_group, mbid))

    def _release(self, mbid):
        return self.budget.fetch(mb.album_release, mbid)

    def _saved_release(self, mbid, group_mbid=None, *, allow_tracklist=False):
        # Fresh provider evidence wins, even when the result was a 404.
        if self.budget.completed(mb.album_release, mbid):
            return None
        matches = self.catalog("release", mbid)
        if matches:
            if len(matches) == 1:
                album = matches[0]
                if album.reference and (not group_mbid or album.group["id"] == group_mbid):
                    return SourceRelease(mbid, album.group["id"], album.reference)
            return None  # Ambiguous or conflicting catalog evidence needs verification.

        if not allow_tracklist or self.budget.attempted(mb.album_release, mbid):
            return None
        self.tracklist_checks.add(mbid)
        row = self.catalog("source_tracklist", mbid)
        if not row:
            return None
        group, reference, fetched = row
        if not 0 <= self.now_us - fetched < SOURCE_TRACKLIST_TTL_US or (group_mbid and group_mbid != group):
            return None
        self.tracklist_hits.add(mbid)
        return SourceRelease(mbid, group, reference)

    def _source_release(self, mbid, group_mbid=None, *, reuse_release=True):
        if reuse_release:
            saved = self._saved_release(mbid, group_mbid, allow_tracklist=True)
            if saved:
                self.saved_source_mbid = mbid
                return saved
        release = self._release(mbid)
        if not release:
            return None
        source = SourceRelease(release["id"], _release_group_id(release), reference_from_release(release))
        if source.mbid == mbid and source.group_mbid and source.reference and reuse_release:
            self.source_write = source
        return source

    def lookup(self, context, song, cache_writes, *, working_scope=None):
        """Identify one group and evaluate the play on its standard reference.

        Args:
            context: Reported artist/title and validated strong identity claims.
            song: Recording and track corroboration for this event.
            cache_writes: List for verified public lookup results prepared off-lock.
            working_scope: Optional (profile ID, event time) for unpublished pinned references.

        Returns:
            AlbumSelection for a known group, or None after a completed miss.

        Raises:
            IdentityConflict: Strong album claims disagree.
            LookupDeferred: Evidence is ambiguous or a bounded lookup cannot finish.
            MetadataUnavailable: MusicBrainz did not return usable identity evidence.
        """
        provider = self.provider_claim(context, cache_writes, reuse_release=True)
        claimed_groups = {context.group_mbid, provider[0] if provider else None} - {None}
        releases = set(context.release_mbids)
        if provider and provider[1]:
            releases.add(provider[1])
        expected_group = next(iter(claimed_groups)) if len(claimed_groups) == 1 else None
        reuse_release = len(releases) == 1 and len(claimed_groups) <= 1
        supplied = {mbid: self._source_release(mbid, expected_group, reuse_release=reuse_release)
                    for mbid in context.release_mbids}
        if any(release is None for release in supplied.values()):
            raise LookupDeferred("supplied_release_unavailable")
        groups = {release.group_mbid for release in supplied.values()}
        if None in groups:
            raise mb.MetadataUnavailable("Missing MusicBrainz release-group membership")
        groups.update(claimed_groups)
        if len(groups) > 1:
            raise IdentityConflict("conflicting_album_claims")
        if groups:
            group = self._known_group(next(iter(groups)))
            source = None
            if len(releases) == 1:
                source_mbid = next(iter(releases))
                source = supplied.get(source_mbid) or self._source_release(source_mbid, group["id"])
                if source is None:
                    raise LookupDeferred("provider_release_unavailable")
                if not source.group_mbid:
                    raise mb.MetadataUnavailable("Missing MusicBrainz release-group membership")
                if source.group_mbid != group["id"]:
                    raise IdentityConflict("release_group_membership_conflict")
            basis = ("supplied_release" if supplied else "supplied_group"
                     if context.group_mbid else "verified_provider")
            lastfm_fallback = bool(
                source and source.reference and source.mbid == context.lastfm_release_mbid
                and group.get("primary-type") == "Album"
                and same_words(context.title, group["title"])
                and same_credit(context.artist, credit_name(group), credit_names(group))
            )
            return self._select(group, song, source, basis, working_scope, lastfm_fallback=lastfm_fallback)
        return self._text_lookup(context, song, cache_writes, working_scope)

    def _known_group(self, group_mbid):
        row = self.catalog("group", group_mbid)
        return row.group if row and row.group.get("primary-type") else self._group(group_mbid)

    def provider_claim(self, context, writes, *, reuse_release=False):
        """Verify Spotify album relationships before preparing a reusable public association.

        Args:
            context: Reported album context and validated identifier claims.
            writes: Output list of prepared public cache writes; no database writes occur here.
            reuse_release: Allow play resolution to use a corroborated saved release relationship.
        """
        if not context.spotify_album:
            return None
        key = stable_key(["spotify-album-v2", context.spotify_album])
        cached = self.catalog("cache", "provider_album", key)
        if cached and cached.status == "no_match" and cached.current(self.now_us):
            cache_lookup("provider_album_policy", "usable_negative")
            return None
        if cached and cached.status == "verified" and cached.album_id and cached.result == {}:
            album = self.catalog("album", cached.album_id)
            group = album.group if album else None
            if group and _provider_plausible(group, None, context):
                cache_lookup("provider_album_policy", "usable_positive")
                return group["id"], cached.release_mbid
            # Some provider titles differ from the canonical group and its aliases.
            release = self._release(cached.release_mbid) if cached.release_mbid else None
            if group and _provider_plausible(group, release, context):
                cache_lookup("provider_album_policy", "usable_positive")
                return group["id"], cached.release_mbid
            raise IdentityConflict("provider_album_metadata_conflict")

        url = f"https://open.spotify.com/album/{context.spotify_album}"
        links = self.budget.fetch(mb.spotify_album_links, url)
        if not links.complete:
            raise LookupDeferred("provider_relationships_truncated")
        if not links.items:
            writes.append(CacheWrite("provider_album", key, "no_match"))
            return None

        reuse_release = reuse_release and len(links.items) == 1
        groups, releases = set(), set()
        for link in links.items:
            group, release_mbid = self._linked_album(link, context, reuse_release=reuse_release)
            groups.add(group["id"])
            if release_mbid:
                releases.add(release_mbid)
        if len(groups) != 1:
            raise IdentityConflict("provider_album_groups_conflict")
        group_mbid = next(iter(groups))
        release_mbid = next(iter(releases)) if len(releases) == 1 else None
        # Install this proof only after the event's strong claims are reconciled.
        writes.append(CacheWrite("provider_album", key, "verified", release_mbid=release_mbid))
        return group_mbid, release_mbid

    def _linked_album(self, link, context, *, reuse_release):
        """Fetch and verify the entity identified by one MusicBrainz URL relationship.

        Args:
            link: One public MusicBrainz URL relationship to a release or release group.
            context: Reported album context and validated identifier claims.
            reuse_release: Whether a saved tracklist can verify release membership for this play.
        """
        target = link.get("target-type")
        if target == "release":
            mbid = public_mbid((link.get("release") or {}).get("id"))
            if mbid and reuse_release and all(value == mbid for value in context.release_mbids):
                saved = self._saved_release(mbid, context.group_mbid)
                if saved:
                    group = self._known_group(saved.group_mbid)
                    # Edition-specific titles or credits still need release detail.
                    if (not context.title or _group_title(group, context.title)) and _provider_plausible(
                        group, None, context
                    ):
                        self.saved_source_mbid = mbid
                        return group, mbid
            release = self._release(mbid) if mbid else None
            group_mbid = _release_group_id(release)
            if not group_mbid:
                raise LookupDeferred("provider_release_unavailable")
        else:
            group_mbid = public_mbid((link.get("release-group") or link.get("release_group") or {}).get("id"))
            if not group_mbid:
                raise mb.MetadataUnavailable("Missing linked release-group identity")
            release = None
        group = self._known_group(group_mbid)
        if not _provider_plausible(group, release, context):
            raise IdentityConflict("provider_album_metadata_conflict")
        return group, release["id"] if release else None

    def _text_lookup(self, context, song, writes, working_scope):
        """Choose one corroborated release group without falling through ambiguous identities.

        Args:
            context: Reported album context and validated identifier claims.
            song: Reported song evidence with the currently selected recording identity.
            writes: Output list of prepared public cache writes; no database writes occur here.
            working_scope: Optional profile ID and event time used to read pinned working windows.
        """
        if not context.title:
            raise LookupDeferred("album_context_missing")
        titles = {context.title, base_album_title(context.title)}
        local_rows = [self.catalog("title", title) for title in sorted(titles)]
        if any(len(rows) >= LOCAL_TITLE_LIMIT for rows in local_rows):
            raise LookupDeferred("local_album_candidates_truncated")
        local_groups = _unique_groups([album.group for rows in local_rows for album in rows])
        local_candidates = _context_candidates(local_groups, context)
        key = stable_key(["album-text-v2", context.artist.strip().casefold(),
                          context.title.strip().casefold(), context.explicit_artist])
        existing = self.catalog("cache", "text_search", key)
        candidates = self._text_candidates(context, local_candidates, existing, key, writes, song, working_scope)
        if not candidates:
            return None
        candidates = self._prefer_plain_album(candidates)
        if len(candidates) != 1:
            raise LookupDeferred("competing_release_groups")

        group = candidates[0]
        local_album = self.catalog("group", group["id"])
        if not local_album or not local_album.group.get("primary-type"):
            group = self._group(group["id"])
        if not _context_candidates([group], context, vetted=True):
            raise LookupDeferred("album_candidate_changed")
        selection = self._select(group, song, None, "album_text", working_scope)
        if selection.unavailable_reason:
            raise LookupDeferred(selection.unavailable_reason)
        if not selection.position:
            raise LookupDeferred("album_track_not_corroborated")
        return selection

    def manual_text_candidates(self, context, local_groups):
        """Select text candidates for an owner-directed manual lookup.

        Args:
            context: Owner-selected album context.
            local_groups: Existing catalog groups with the selected title.
        """
        candidates = _context_candidates(local_groups, context)
        if not candidates:
            candidates = self._search_groups(context)
        return self._prefer_plain_album(candidates)

    def _prefer_plain_album(self, candidates):
        """Remove only a confirmed plain Single duplicating a plain Album identity.

        Args:
            candidates: Already-ranked candidates from the winning text evidence tier.
        """
        albums = {_plain_identity(group, "Album") for group in candidates} - {None}
        singles = {_plain_identity(group, "Single") for group in candidates} - {None}
        collisions = albums & singles
        if not collisions:
            return candidates
        # Search summaries and cached rows may have stale types or credits. Recheck
        # both sides before allowing a collision to resolve automatically.
        collision_album_ids = {group["id"] for group in candidates if _plain_identity(group, "Album") in collisions}
        collision_single_ids = {group["id"] for group in candidates if _plain_identity(group, "Single") in collisions}
        checked = [self._group(group["id"]) if (
            _plain_identity(group, "Album") in collisions or _plain_identity(group, "Single") in collisions
        ) else group for group in candidates]
        confirmed_albums = {_plain_identity(group, "Album") for group in checked
                            if group["id"] in collision_album_ids} - {None}
        return [group for group in checked if not (
            group["id"] in collision_single_ids and _plain_identity(group, "Single") in confirmed_albums
        )]

    def _text_candidates(self, context, local, existing, key, writes, song, working_scope):
        """Reuse corroborated local candidates or perform bounded public title searches.

        Args:
            context: Reported album context and validated identifier claims.
            local: Public locally saved title candidates.
            existing: Detached existing cache envelope, if any.
            key: Named catalog fact and its lookup arguments.
            writes: Output list of prepared public cache writes; no database writes occur here.
            song: Reported song evidence with the currently selected recording identity.
            working_scope: Optional profile ID and event time used to read pinned working windows.
        """
        if len(local) == 1 and not existing:
            group = local[0]
            album = self.catalog("group", group["id"])
            working = self._working(group, working_scope, song)
            reference = working.reference if working else album.reference if album else None
            if (reference and _group_title(group, context.title)
                    and match_position(song, reference, album_artist=credit_name(group))):
                return local
        if existing and existing.current(self.now_us):
            if existing.status == "no_match" and existing.result == {}:
                cache_lookup("text_search_policy", "usable_negative")
                return local
            entries = existing.candidates()
            if entries:
                cache_lookup("text_search_policy", "usable_candidates")
                verified = [self._known_group(candidate.group_mbid) for candidate in entries]
                return _context_candidates(_unique_groups([*verified, *local]), context, vetted=True)

        base = base_album_title(context.title)
        has_suffix = base != context.title
        ranked = self._search_groups(context, exact_only=has_suffix)
        if not ranked and has_suffix:
            ranked = self._search_groups(replace(context, title=base))
        if not ranked:
            legacy = self._legacy_candidate(context)
            if legacy and _group_title(legacy, context.title):
                ranked = _ranked_context([legacy], context)
        entries = tuple(CacheCandidate(group["id"]) for group in ranked)
        writes.append(CacheWrite("text_search", key, "candidates" if entries else "no_match", entries))
        return _context_candidates(_unique_groups([*ranked, *local]), context, vetted=True)

    def _search_groups(self, context, *, exact_only=False):
        """Try bounded fielded, broad and compilation group searches in order.

        Args:
            context: Artist and full or normalized album title to send to MusicBrainz.
            exact_only: Require the full reported title or alias before normalizing it.
        """
        searches = [(context.artist, False), (context.artist, True)]
        if not context.explicit_artist:
            # A Last.fm song artist can differ from the album's Various Artists credit.
            searches.append(("", True))
        seen = []
        for artist, broad in searches:
            options = {"broad": True} if broad else {}
            page = self.budget.fetch(mb.find_album_groups, artist, context.title, **options)
            if not page.complete:
                raise LookupDeferred("album_search_truncated")
            seen.extend(group for group in page.items if artist or _compilation(group))
            ranked = _ranked_context(_unique_groups(seen), context, exact_only=exact_only)
            if ranked:
                return ranked
        return []

    def _legacy_candidate(self, context):
        """Reverify a migrated positive candidate against current MusicBrainz identity.

        Args:
            context: Reported album context and validated identifier claims.
        """
        # The migration retained old positive rows under this frozen namespace.
        fields = ["musicbrainz-import-v2", context.artist.strip().casefold(), context.title.strip().casefold()]
        legacy_key = hashlib.sha256("|".join(fields).encode()).hexdigest()
        cached = self.catalog("cache", "text_search", stable_key(["legacy-cache-v1", legacy_key]))
        if not cached or cached.status != "candidates":
            return None
        record = cached.result.get("legacy_metadata")
        mbid = public_mbid(record.get("release_group_mbid")) if isinstance(record, dict) else None
        if (cached.result.get("verification_required") is not True or not mbid
                or not same_words(cached.result.get("artist"), context.artist)
                or not same_words(cached.result.get("album"), context.title)):
            return None
        # Do not trust the old match score, release, tracklist or any embedded enrichment.
        current = self.budget.fetch(mb.album_group, mbid)
        return _canonical_group(current) if current else None

    def _working(self, group, scope, song, source=None, *, lastfm_fallback=False):
        """Select the earliest compatible pinned reference for a late event.

        If no reference establishes a position, retain the earliest snapshot so
        unresolved evidence cannot silently switch to a newer default.

        Args:
            group: Verified release group whose pinned references are considered.
            scope: Profile and play time used to select applicable windows.
            song: Submitted song and currently selected recording evidence.
            source: Verified source release, when one is established.
            lastfm_fallback: Native Last.fm claim with an exactly corroborated album identity.
        """
        if scope is None:
            return None
        candidates = self.catalog("working", *scope, group["id"])
        source_ref = source.reference if source else None
        earliest_bonus = None
        for candidate in candidates:
            position, bonus = standard_position(
                song, candidate.reference, source_ref, album_artist=credit_name(group),
                album_title=group["title"], verified_same_group=bool(source and source.group_mbid == group["id"]),
            )
            if position:
                return candidate
            if bonus and earliest_bonus is None:
                earliest_bonus = candidate
        if earliest_bonus:
            return earliest_bonus
        if lastfm_fallback:
            for candidate in candidates:
                if lastfm_position(song, candidate.reference, source_ref, album_artist=credit_name(group)):
                    return candidate
        return next(iter(candidates), None)

    def _select(self, group, song, source, basis, working_scope, *, lastfm_fallback=False):
        """Use a pinned or shared standard and use source data only as track evidence.

        Args:
            group: Verified MusicBrainz release group.
            song: This play's submitted title, credit, catalog duration and recording.
            source: Release whose identity was independently verified, if unique.
            basis: Provenance of the verified album group.
            working_scope: Optional profile ID and event time for the pinned reference.
            lastfm_fallback: Native Last.fm claim with an exactly corroborated album identity.
        """
        if group.get("primary-type") not in (None, "Album") and basis != "album_text":
            return AlbumSelection(group, basis)
        album = self.catalog("group", group["id"])
        working = self._working(group, working_scope, song, source, lastfm_fallback=lastfm_fallback)
        default = album.reference if album else None
        default_release = None
        if not default and not working:
            try:
                default, default_release, reason = self.representative(group)
            except LookupDeferred as exc:
                reason = str(exc)
            except mb.MetadataUnavailable:
                reason = "provider_unavailable"
            if not default:
                return AlbumSelection(group, basis, unavailable_reason=reason)
        reference = working.reference if working else default
        position, bonus = standard_position(
            song, reference, source.reference if source else None, album_artist=credit_name(group),
            album_title=group["title"], verified_same_group=bool(source and source.group_mbid == group["id"]),
        )
        if lastfm_fallback and not position and not bonus:
            position = lastfm_position(song, reference, source.reference, album_artist=credit_name(group))
        return AlbumSelection(
            group, basis, default=default, default_release=default_release, working=working,
            source_release_mbid=source.mbid if source else None, position=position, known_bonus=bonus,
        )

    def representative(self, group):
        """Find the first usable official standard release in deterministic order.

        Args:
            group: Verified MusicBrainz group with its title and aliases.

        Returns:
            Reference, its descriptive release data, and a reason when unavailable.
        """
        group_mbid = group["id"]
        prior = deepcopy(self.reference_scan) if self.reference_scan.get("group_mbid") == group_mbid else {}
        # Versioned scan state avoids trusting a pre-pagination rejection list.
        if prior.get("version") != 1:
            prior = {"group_mbid": group_mbid, "version": 1, "offset": 0,
                     "candidates": [], "seen": [], "rejected": [], "complete": False}
        self.reference_scan = prior
        while not prior["complete"]:
            offset = prior["offset"]
            try:
                page = (self.budget.fetch(mb.album_releases, group_mbid, offset=offset)
                        if offset else self.budget.fetch(mb.album_releases, group_mbid))
            except mb.InconsistentPage:
                # A shrinking or reordered catalog invalidates the saved offset.
                self.reference_scan = {}
                raise LookupDeferred("reference_browse_changed")
            seen = set(prior.get("seen", []))
            page_ids = [row.get("id") for row in page.items]
            changed_total = offset and prior.get("total") != page.total
            if changed_total or len(set(page_ids)) != len(page_ids) or seen.intersection(page_ids):
                # A changing browse order invalidates this snapshot; retry from zero.
                self.reference_scan = {}
                raise LookupDeferred("reference_browse_changed")
            if not page.items and not page.complete:
                raise LookupDeferred("reference_browse_no_progress")
            prior["total"] = page.total
            for release in page.items:
                if (public_mbid(release.get("id")) and release.get("status") == "Official"
                        and not _expanded_release(group, release) and not unsuitable_video_program(release)):
                    key = list(representative_order(release))
                    prior["candidates"].append(key)
            prior["seen"] = sorted(seen | set(page_ids))
            prior["offset"] += len(page.items)
            prior["complete"] = page.complete
        rejected = set(prior["rejected"])
        remaining = [row for row in sorted(prior["candidates"]) if row[-1] not in rejected]
        for key in remaining[:REFERENCE_FETCH_LIMIT]:
            release = self._release(key[-1])
            if release and _release_group_id(release) == group_mbid and release.get("status") in (None, "Official"):
                reference = reference_from_release(release)
                if (reference and not _expanded_release(group, release) and not unsuitable_video_program(release)
                        and not repeated_formats(reference)):
                    return reference, release, None
            rejected.add(key[-1])
            prior["rejected"] = sorted(rejected)
        if len(remaining) > REFERENCE_FETCH_LIMIT:
            return None, None, "reference_candidates_truncated"
        # Retry a completed unsuccessful scan afresh to allow provider corrections.
        self.reference_scan = {}
        return None, None, "group_tracklist_unavailable"


def _unique_groups(groups):
    return list({group.get("id"): group for group in groups}.values())


def _provider_plausible(group, release, context):
    """Check source album context against a provider-linked group and edition.

    Args:
        group: Verified MusicBrainz release group.
        release: MusicBrainz release data being checked or projected.
        context: Reported album context and validated identifier claims.
    """
    if not context.title:
        return same_credit(context.artist, credit_name(group), credit_names(group)) or bool(
            release and same_credit(context.artist, credit_name(release), credit_names(release))
        )
    if not (_group_title(group, context.title) or (release and same_words(release.get("title"), context.title))):
        return bool(_context_candidates([group], context, vetted=True))
    if same_credit(context.artist, credit_name(group), credit_names(group)) or (release and same_credit(context.artist, credit_name(release), credit_names(release))):
        return True
    return not context.explicit_artist and _compilation(group)
