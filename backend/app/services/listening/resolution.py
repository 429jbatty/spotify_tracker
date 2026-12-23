"""Prepare due listening matches off-lock and commit fenced resolution evidence."""

from dataclasses import dataclass, replace

import structlog

from backend.app.clients import musicbrainz as mb
from backend.app.config import get_settings
from backend.app.database.repositories.release_tracklist_cache import prune_tracklists, put_tracklist
from backend.app.database.repositories.album_records import album_display_key
from backend.app.database.repositories.listening.transaction import listening_write, require_write
from backend.app.database.repositories.listening_catalog_repository import CacheResult, ListeningCatalogRepository
from backend.app.database.repositories.recording_mapping_repository import DAY_US, RecordingMappingRepository
from backend.app.database.repositories.song_event_repository import SongEventRepository
from backend.app.database.transactions import begin_read
from backend.app.persistence_logging import database_error_fields
from backend.app.services.metadata.listening_lookup import (
    SOURCE_TRACKLIST_TTL_US, AlbumSelection, BatchBudget, IdentityConflict,
    ListeningAlbumLookup, LookupDeferred, SourceRelease,
)
from backend.app.services.metadata.recording_lookup import RecordingResult, find_recording, upstream_recordings
from backend.app.services.metadata.records import listening_album_description, listening_cover_url
from backend.app.services.metadata.reference import Reference

from .scheduling import budget_order, schedule_retry
from .plays import stable_key, utc_us
from .resolution_inputs import CatalogFacts, EventInput, reported_context

from backend.app.observability import observed, current_operation, count, set_fields, stage
from backend.app.observability.database import stage_effects, stage_summary
from backend.app.observability.measurements import measured

logger = structlog.get_logger(__name__)
DUE_BATCH_SIZE = 100
CANDIDATE_TTL_US = 7 * DAY_US


@dataclass(frozen=True)
class EventResolution:
    """One prepared event decision with all inputs needed for a guarded commit."""

    event: EventInput
    dependencies: tuple
    selection: AlbumSelection | None
    status: str
    explanation: dict
    next_check_us: int | None
    recording: RecordingResult | None
    cache_writes: tuple
    source_write: SourceRelease | None = None


@dataclass(frozen=True)
class ResolutionBatch:
    """Bounded resolution results that Phase 5 can rebuild in the same write."""

    selected: int
    applied: int
    affected: frozenset[tuple[int, int]]
    applied_polls: tuple[tuple[int, int], ...] = ()


def _needs_recording(event, supplied, now_us):
    state = event.mapping
    return not (supplied or state.own or state.automatic) and (
        state.next_check_us is None or state.next_check_us <= now_us
    )


def _search_album(lookup, context, song, writes, event):
    """Identify album context and classify unresolved or conflicting evidence.

    Args:
        lookup: Album lookup composed with detached catalog reads and a shared request budget.
        context: Reported album context and validated identifier claims.
        song: Reported song evidence with the currently selected recording identity.
        writes: Output list of prepared public cache writes; no database writes occur here.
        event: Detached play evidence, profile identity and current mapping state.
    """
    try:
        selection = lookup.lookup(context, song, writes, working_scope=(event.user_id, event.listened_at_us))
    except mb.MetadataUnavailable:
        return None, "pending", "provider_unavailable"
    except LookupDeferred as exc:
        return None, "pending", str(exc)
    except IdentityConflict as exc:
        return None, "conflict", str(exc)
    if not selection:
        return None, "no_match", "album_not_found"
    if selection.unavailable_reason:
        return selection, "pending", selection.unavailable_reason
    if selection.group.get("primary-type") and selection.group["primary-type"] != "Album":
        return selection, "resolved", "non_album_group"
    if not selection.group.get("primary-type"):
        return selection, "pending", "album_type_unavailable"
    if selection.position:
        return selection, "resolved", "matched_position"
    if selection.known_bonus:
        return selection, "resolved", "bonus_track"
    return selection, "pending", "position_not_established"


def _explanation(selection, song, recording_basis, reason):
    """Retain sufficient evidence to match the event against a pinned reference.

    Args:
        selection: Verified album group and its current or pinned standard reference.
        song: Reported song evidence with the currently selected recording identity.
        recording_basis: Provenance of the selected recording identity.
        reason: Stable explanation code for the prepared result.
    """
    explanation = {"version": 1, "reason": reason, "recording_mbid": song.recording_mbid,
                   "recording_basis": recording_basis, "reported_position": song.reported_position}
    if not selection:
        return explanation
    reference, position = selection.reference, selection.position
    explanation.update({
        "group_mbid": selection.group["id"],
        "primary_type": selection.group.get("primary-type"),
        "album_basis": selection.basis,
        "verified_release_mbid": selection.source_release_mbid,
        "reference_release_mbid": reference.release_mbid if reference else None,
        "reference_digest": stable_key(reference.tracklist).hex() if reference else None,
        "reference_basis": ("pinned_attempt" if selection.working else "representative_default") if reference else None,
        "pinned_attempt_id": selection.working.attempt_id if selection.working else None,
        "matched_position": position.position if position else None,
        "position_method": position.method if position else None,
        "reference_recording_mbid": position.recording_mbid if position else None,
        "source_recording_mbid": position.source_recording_mbid if position else None,
        "cross_release_correspondence": bool(position and position.cross_release),
    })
    if position and position.basis:
        explanation["position_basis"] = position.basis
    if position and not song.recording_mbid:
        played = position.source_recording_mbid if position.cross_release else position.recording_mbid
        if played:
            explanation.update(recording_mbid=played, recording_basis="matched_track")
    return explanation


def _plan_event(event, report, lookup, recording_results, upstream, now_us):
    """Resolve an event without carrying its profile-specific inputs into shared caches.

    Args:
        event: Detached play evidence, profile identity and current mapping state.
        report: Projected album context, song evidence and supplied recording identity.
        lookup: Album lookup composed with detached catalog reads and a shared request budget.
        recording_results: Per-pass memo containing only album-independent recording lookups.
        upstream: Validated positive recording results from optional ListenBrainz lookup.
        now_us: Fixed operation time in UTC epoch microseconds.
    """
    lookup.source_write = None
    context, raw_song, supplied = report
    prior_scan = (event.explanation or {}).get("reference_scan")
    lookup.reference_scan = prior_scan if isinstance(prior_scan, dict) else {}
    writes = []
    album_inferred = False
    automatic = recording_results.get(event.submitted_id)
    if _needs_recording(event, supplied, now_us) and not automatic:
        automatic = upstream.get(event.query)
    recording, basis = event.mapping.selected(supplied, automatic=automatic.mbid if automatic else None)
    song = replace(raw_song, recording_mbid=recording)
    selection, status, reason = _search_album(lookup, context, song, writes, event)

    if _needs_recording(event, supplied, now_us) and automatic is None and status != "conflict":
        position = selection.position if selection else None
        if (position and position.method == "title" and not position.basis
                and not position.cross_release and position.recording_mbid
                and selection.basis == "album_text" and not recording):
            automatic = RecordingResult(position.recording_mbid, "exact_match")
            # Album-derived evidence belongs to this plan and its catalog fences.
            # Sharing it would let another plan commit it after these fences fail.
            album_inferred = True
        elif (not position and reason not in {"bonus_track", "provider_unavailable"}
              and event.submitted_id not in recording_results):
            try:
                automatic = find_recording(lookup.budget, event.query, event.duration_ms)
            except (LookupDeferred, mb.MetadataUnavailable) as exc:
                # An incomplete recording search cannot establish a negative result.
                automatic = None
                deferred = str(exc) if isinstance(exc, LookupDeferred) else "provider_unavailable"
                if status == "no_match" or (status == "pending" and deferred != "recording_search_truncated"):
                    status, reason = "pending", deferred
        if automatic and automatic.mbid and automatic.mbid != recording:
            recording, basis = event.mapping.selected(supplied, automatic=automatic.mbid)
            song = replace(raw_song, recording_mbid=recording)
            if status != "resolved":
                writes.clear()
                selection, status, reason = _search_album(lookup, context, song, writes, event)
    if _needs_recording(event, supplied, now_us):
        if not album_inferred and automatic is not None:
            recording_results[event.submitted_id] = automatic
    else:
        automatic = None

    explanation = _explanation(selection, song, basis, reason)
    next_check = schedule_retry(event, status, explanation, now_us,
                                cached_miss=reason == "album_not_found" and not writes and automatic is None)
    if status == "pending" and lookup.reference_scan:
        explanation["reference_scan"] = lookup.reference_scan
    public_writes = tuple(write for write in writes if write.status != "verified"
                          or selection and status != "conflict")
    source = lookup.source_write
    if status == "conflict" or (selection and selection.default and source
                                and selection.default.release_mbid == source.mbid):
        # The standard tracklist is already stored by the shared album catalog.
        source = None
    return EventResolution(event, lookup.catalog.dependencies(), selection, status, explanation, next_check,
                           automatic, public_writes, source)


@measured("prepare_matches", detail=True)
def prepare_resolution_batch(session, *, now_us, user_id=None, source_id=None, requested_ids=None, preferred_ids=()):
    """Read due evidence, then prepare provider-backed decisions outside SQLite transactions.

    Args:
        session: Idle worker session.
        now_us: Fixed due-work selection time.
        user_id: Optional authorized profile scope.
        source_id: Optional import origin for fallback work from that receipt.
        requested_ids: Explicit operator-selected plays for a single profile.
        preferred_ids: Current acquisition IDs considered before retained backlog.

    Returns:
        Event decisions, with their profile, event, matching and catalog fences.
    """
    # A caller can retain ORM rows across commits (expire_on_commit=False).
    # Read fresh evidence rather than reusing those earlier in-memory values.
    if session.in_transaction():
        raise RuntimeError("Resolution preparation requires an idle session")
    session.expire_all()
    events = SongEventRepository(session)
    with stage("select_due", detail=True):
        with session.begin():
            begin_read(session)
            if requested_ids is not None:
                pending = events.requested(user_id, requested_ids, now_us=now_us)
            else:
                pending = events.due(now_us=now_us, user_id=user_id, source_id=source_id,
                                     preferred_ids=preferred_ids, limit=DUE_BATCH_SIZE)
            inputs = [EventInput.capture(events, event) for event in pending]
            count("resolution_due_events", len(pending))
    if not inputs:
        return []

    reports, conflicts = {}, {}
    for event in inputs:
        if event is None:
            continue
        if (event.explanation or {}).get("album_basis") == "manual":
            continue
        if event.album_id:
            # The application can set a private association explicitly; it must
            # not be replaced by automatic identity or promoted to the public cache.
            with session.begin():
                album = ListeningCatalogRepository(session).get(event.album_id, user_id=event.user_id)
                if album.owner_user_id is not None:
                    continue
        try:
            reports[event.event_id] = reported_context(event)
        except IdentityConflict as exc:
            conflicts[event.event_id] = str(exc)

    catalog = CatalogFacts(session, now_us=now_us)
    lookup = ListeningAlbumLookup(catalog, BatchBudget(allow_503_recovery=True), now_us)
    upstream = upstream_recordings(event.query for event in inputs if event and event.event_id in reports
                                  and _needs_recording(event, reports[event.event_id][2], now_us))
    recording_results, results = {}, []
    reused_sources = {}
    for event in budget_order(inputs, lookup.budget):
        if event.event_id in conflicts:
            results.append(EventResolution(event, (), None, "conflict",
                                           {"version": 1, "reason": conflicts[event.event_id]}, None, None, ()))
        elif event.event_id in reports:
            had_capacity = lookup.budget.remaining and not lookup.budget.cooling_down
            lookup.saved_source_mbid = None
            plan = _plan_event(event, reports[event.event_id], lookup, recording_results, upstream, now_us)
            # A retry with no chance to run keeps its place and overdue timestamp.
            if (event.next_check_us is not None and not had_capacity
                    and plan.explanation["reason"] in {"batch_budget", "provider_cooldown"}
                    and not plan.cache_writes and not plan.recording
                    and plan.explanation.get("reference_scan") == (event.explanation or {}).get("reference_scan")):
                continue
            if lookup.saved_source_mbid:
                reused_sources[len(results)] = lookup.saved_source_mbid
            results.append(plan)

    # A later edition check may have fetched fresher evidence, including a 404.
    # Reconcile earlier local decisions from this pass's memo without new calls.
    lookup.budget.remaining = 0
    for index, mbid in reused_sources.items():
        if lookup.budget.completed(mb.album_release, mbid):
            event = results[index].event
            results[index] = _plan_event(event, reports[event.event_id], lookup, recording_results, upstream, now_us)
    lookup.report_tracklist_reuse()
    count("resolution_prepared_plans", len(results))
    return results


def _persist_album(catalog, selection, now_us):
    """Create or enrich the shared group without replacing a usable default reference.

    Args:
        catalog: Repository for verified shared album metadata.
        selection: Verified album group and its current or pinned standard reference.
        now_us: Fixed operation time in UTC epoch microseconds.
    """
    row = catalog.shared_group(selection.group["id"])
    description = listening_album_description(selection.group, selection.default_release)
    if row is None:
        row = catalog.create(artist=description["artist"], name=description["name"],
                             album_key=album_display_key(description["artist"], description["name"]),
                             release_group_mbid=description["release_group_mbid"])
    if (selection.default_release or not row.metadata_json.get("primary_type") or row.metadata_updated_at_us is None):
        catalog.update_description(row, description=description, image_url=listening_cover_url(selection.default_release),
                                   now_us=now_us)
    if selection.default and not Reference.saved(row.release_mbid, row.tracklist_json):
        catalog.set_reference(row.id, user_id=None, release_mbid=selection.default.release_mbid,
                              tracklist=selection.default.tracklist, now_us=now_us)
    return row.id


@measured("apply_matches")
def apply_resolution_batch(session, plans, *, now_us):
    """Apply revalidated results in the calling write unit.

    Args:
        session: Session with an active listening_write.
        plans: Off-lock prepared results from prepare_resolution_batch.
        now_us: Commit timestamp.

    Returns:
        ResolutionBatch with the affected profile/album windows for in-transaction rebuilding.
    """
    require_write(session)
    # Flush legitimate caller mutations, then reload every fence beneath the
    # SQLite write lock, even when the caller retains strong ORM references.
    session.flush()
    session.expire_all()
    events = SongEventRepository(session)
    facts, ready = {}, []
    for plan in plans:
        try:
            row = events.get(plan.event.user_id, plan.event.event_id)
        except KeyError:
            continue
        current = EventInput.capture(events, row)
        if not current or not plan.event.matches(current):
            continue
        valid = True
        for key, expected in plan.dependencies:
            if key not in facts:
                facts[key] = CatalogFacts.read(session, key)
            if facts[key] != expected:
                valid = False
                break
        if valid:
            ready.append(plan)

    catalog = ListeningCatalogRepository(session)
    mappings = RecordingMappingRepository(session)
    albums, recorded, cached, affected = {}, set(), set(), set()
    sources = {plan.source_write.mbid: plan.source_write for plan in ready if plan.source_write}
    if sources:
        prune_tracklists(session, now_us - SOURCE_TRACKLIST_TTL_US)
        for source in sources.values():
            put_tracklist(session, source.mbid, source.group_mbid, source.reference.tracklist, now_us)
    for plan in ready:
        event, selection = plan.event, plan.selection
        album_id = None
        if selection:
            group_mbid = selection.group["id"]
            # An earlier plan may have supplied only descriptive metadata.
            if group_mbid not in albums or selection.default_release:
                albums[group_mbid] = _persist_album(catalog, selection, now_us)
            album_id = albums[group_mbid]
            affected.add((event.user_id, album_id))
        if event.album_id:
            affected.add((event.user_id, event.album_id))
        if plan.recording and event.submitted_id not in recorded:
            mappings.record_auto(event.submitted_id, recording_mbid=plan.recording.mbid,
                                 match_type=plan.recording.match_type, now_us=now_us)
            recorded.add(event.submitted_id)
        for write in plan.cache_writes:
            cache_id = write.kind, write.key
            if cache_id in cached:
                continue
            retry = None if write.status == "verified" else now_us + (
                DAY_US if write.status == "no_match" else CANDIDATE_TTL_US
            )
            catalog.cache(kind=write.kind, query_key=write.key, status=write.status,
                          result=CacheResult(write.candidates), now_us=now_us,
                          album_id=album_id if write.status == "verified" else None,
                          release_mbid=write.release_mbid, next_check_us=retry)
            cached.add(cache_id)
        events.resolve(event.user_id, event.event_id, album_id=album_id, status=plan.status,
                       explanation=plan.explanation, next_check_us=plan.next_check_us)
    stage_effects(session, resolution_applied_plans=len(ready), resolution_stale_plans=len(plans) - len(ready))
    for plan in ready:
        stage_effects(session, **{f"resolution_{plan.status}_events": 1})
        reason = plan.explanation.get("reason")
        safe_reasons = {"provider_unavailable", "provider_cooldown", "batch_budget", "reference_budget", "position_not_established",
                        "album_type_unavailable", "album_context_missing", "supplied_release_unavailable",
                        "provider_relationships_truncated", "provider_release_unavailable", "local_album_candidates_truncated",
                        "competing_release_groups", "album_candidate_changed", "album_track_not_corroborated",
                        "album_search_truncated", "reference_browse_changed", "reference_browse_no_progress",
                        "recording_search_truncated", "reference_candidates_truncated", "album_not_found", "matched_position", "bonus_track", "non_album_group",
                        "conflicting_album_claims", "provider_album_metadata_conflict", "release_group_membership_conflict"}
        stage_summary(session, "resolution", {"resolution_status": plan.status,
                      "reason": reason if reason in safe_reasons else "other"}, event_count=1)
        if plan.status == "pending" and reason in {"provider_unavailable", "batch_budget", "reference_budget", "position_not_established", "album_type_unavailable"}:
            stage_effects(session, **{f"resolution_pending_{reason}": 1})
    polls = tuple((p.event.user_id, p.event.event_id) for p in ready
                  if p.selection and isinstance(metadata := p.event.original.get("source_metadata"), dict)
                  and metadata.get("format") == "recent_play")
    return ResolutionBatch(len(plans), len(ready), frozenset(affected), polls)


@observed("metadata_resolution", reuse=True, context=lambda session, **scope: {"user_id": scope.get("user_id"), "scope": "profile" if scope.get("user_id") is not None else "multi_profile"})
def resolve_due_events(session, *, user_id=None, source_id=None, requested_ids=None, preferred_ids=(), now_us=None):
    """Run one bounded due-work pass independently of connection and receipt status.

    Args:
        session: Caller-owned SQLAlchemy session for the stated read or write unit.
        user_id: Optional profile scope for due-work selection.
        source_id: Optional import origin used to prioritize receipt backlog.
        requested_ids: Explicit operator-selected plays for a single profile.
        preferred_ids: Current acquisition event IDs considered before older due work.
        now_us: Fixed operation time in UTC epoch microseconds.
    """
    if now_us is None:
        now_us = utc_us()
    plans = prepare_resolution_batch(session, user_id=user_id, source_id=source_id,
                                     preferred_ids=preferred_ids, requested_ids=requested_ids, now_us=now_us)
    if not plans:
        current_operation().outcome = "no_work"
        return ResolutionBatch(0, 0, frozenset())
    pending_before = current_operation().counters.get("resolution_pending_events", 0)
    with listening_write(session):
        result = apply_resolution_batch(session, plans, now_us=now_us)
        from .completion import rebuild_affected
        with stage("rebuild_listens"):
            rebuild_affected(session, result.affected, now_us)
            if result.applied_polls and get_settings().spotify_native_publication_enabled:
                from .spotify_publication import publish_spotify_prefixes
                publish_spotify_prefixes(session, result.applied_polls, now_us)
    pending_committed = current_operation().counters.get("resolution_pending_events", 0) - pending_before
    if result.applied and pending_committed == result.applied:
        current_operation().outcome = "deferred"
    elif not result.applied:
        current_operation().outcome = "conflict"
    return result


@observed("metadata_resolution", reuse=True, context=lambda session, **scope: {"user_id": scope.get("user_id"), "scope": "profile" if scope.get("user_id") is not None else "multi_profile"})
def run_due_resolution(session, **scope):
    """Keep optional matching failures independent of an already committed acquisition.

    Args:
        session: Caller-owned SQLAlchemy session for the stated read or write unit.
        scope: Keyword selection arguments forwarded to resolve_due_events.
    """
    try:
        result = resolve_due_events(session, **scope)
    except Exception as exc:
        current_operation().outcome = "failed"
        set_fields(error_type=type(exc).__name__)
        logger.warning("listening_resolution_failed", error_type=type(exc).__name__, **database_error_fields(exc))
        return None
    if result.selected:
        logger.info("listening_resolution_completed", selected=result.selected, applied=result.applied)
    return result
