"""Frozen Spotify completion comparator for early November main (6234988).

Reconstruct tracking.py, spotify_manager.py and spotify_tracking_service.py
from retained polls. Start with an empty library. Use receipt time for the poll
clock and the first report's edition metadata in place of a live album lookup.
This measures qualifying batches before enrichment or persistence.
"""

from collections import Counter
from itertools import groupby
from hashlib import sha256


STALE_US = 48 * 3600 * 1_000_000


def _sessions(events, indices):
    """Replay one profile, retaining original indices including repeated tracks."""
    active = {}
    watermark = None
    sessions = []
    skipped = 0
    for now, batch in groupby(indices, key=lambda i: events[i]["batch"]):
        active = {album: plays for album, plays in active.items()
                  if events[plays[-1]]["offset"] >= now - STALE_US}
        # Spotify returned the latest 50, then the client filtered by last_checked.
        poll = list(batch)
        fresh = [i for i in poll[-50:] if watermark is None or events[i]["offset"] > watermark]
        skipped += len(poll) - len(fresh)
        if fresh:
            watermark = events[fresh[-1]]["offset"]
        for i in fresh:
            event = events[i]
            album = event["album"]
            if album in active or event["kind"] == "album":
                active.setdefault(album, []).append(i)

        # Check once at poll end. A later batch can start the album again.
        for album, plays in list(active.items()):
            total = events[plays[0]]["total"]
            distinct = len({events[i]["track"] for i in plays})
            if distinct / total >= 0.9:
                published = list(dict.fromkeys(events[i]["published"] for i in plays
                                               if events[i]["published"] is not None))
                sessions.append(dict(indices=plays, distinct=distinct, total=total, published=published))
                del active[album]
    return sessions, skipped


def compare(events):
    """Pair by shared credited events only when both sessions have one partner.

    Input offsets and poll batches are microseconds on the same relative clock.
    Only counts are public. Keep candidates and their play links private.
    Ambiguous counts November candidates. Current-only counts published listens
    with no shared play in any qualifying November batch.
    """
    result = dict(candidates=[], current=0, current_only=0, paired=0, november_only=0, ambiguous=0, skipped=0)
    order = sorted(range(len(events)), key=lambda i: (events[i]["profile"], events[i]["batch"], events[i]["offset"]))
    for _, indices in groupby(order, key=lambda i: events[i]["profile"]):
        rows = list(indices)
        current = {events[i]["published"] for i in rows if events[i]["published"] is not None}
        sessions, skipped = _sessions(events, rows)
        overlaps = Counter(key for session in sessions for key in session["published"])
        result["skipped"] += skipped
        result["current"] += len(current)
        result["current_only"] += len(current - overlaps.keys())
        for session in sessions:
            links = session["published"]
            if not links:
                status = "november_only"
            elif len(links) == 1 and overlaps[links[0]] == 1:
                status = "paired"
            else:
                status = "ambiguous"
            session["status"] = status
            result[status] += 1
        result["candidates"].extend(sessions)
    return result


# Reviewed session membership within the fingerprinted capture, in review order.
# Keys fingerprint the list of event indices. No listener or album IDs are published.
REVIEWS = {
    "1167c05b410ea823": "metadata",
    "30d598bf931af06f": "supported",
    "ad9663a34e2c7ed9": "metadata",
    "a2afa312bd34b23e": "supported",
    "8a43dc988f598a0e": "edition",
    "e0538a56ca396ab1": "supported",
    "db71b4f45bc04a0e": "metadata",
    "753d5fd99f33c75f": "supported",
    "5b5b3e13159f43d6": "supported",
    "c368eb6b816ed2b8": "unresolved",
    "5ec6a7651cee9bee": "unresolved",
    "b82e12abcfbfb7ff": "supported",
    "d850de217e353951": "unresolved",
    "a0d899e7b9f8b37f": "edition",
}


def summarize(events, crossing_indices):
    """Compare frozen session overlap separately from projected threshold crossings."""
    result = compare(events)
    sessions = result.pop("candidates")
    result["candidates"] = len(sessions)
    result["revision"] = "6234988cd089d4fd3d1ecf5367393766eace5bf0"
    projected = compare([{**e, "published": crossing_indices.get(i)} for i, e in enumerate(events)])
    projected_sessions = {tuple(c["indices"]): c["status"] for c in projected["candidates"]}
    result["projected_ambiguous"] = projected["ambiguous"]
    groups = {}
    seen = set()
    for session in sessions:
        indices = session["indices"]
        label = session["status"]
        if label == "november_only":
            fingerprint = sha256(str(indices).encode()).hexdigest()[:16]
            label = REVIEWS[fingerprint]
            seen.add(fingerprint)
        row = groups.setdefault(label, {"sessions": 0, "with_crossing": 0})
        row["sessions"] += 1
        row["with_crossing"] += projected_sessions[tuple(indices)] == "paired"
    if seen != REVIEWS.keys():
        raise ValueError("Historical candidate set changed. Review labels before continuing.")
    return {**result, "review": groups}


def display(result, replay):
    print(f"\nNovember Spotify comparator  |  {result['revision'][:7]}")
    print(f"  {result['candidates']} candidates, {result['paired']} paired, "
          f"{result['november_only']} November only, {result['current_only']} current only, "
          f"{result['ambiguous']} ambiguous")
    for label, row in result["review"].items():
        detail = f", {row['with_crossing']} with a projected crossing" if replay else ""
        print(f"  {label}: {row['sessions']}{detail}")
