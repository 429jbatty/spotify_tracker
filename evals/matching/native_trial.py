"""Offline Spotify edition qualification from retained poll evidence only."""

from collections import defaultdict

from evals.matching.windows import crossings


def _identity(value):
    # Capture aliases start at zero. Handwritten scenarios can use opaque strings.
    return (type(value) is int and value >= 0) or (isinstance(value, str) and bool(value.strip()))


def _positive(value):
    return type(value) is int and value > 0


def _edition(entries):
    """Reject conflicting evidence across the entire frozen profile/edition."""
    if any(event.get("kind") != "album" for _, event in entries):
        return []
    totals = {event["total"] for _, event in entries if _positive(event.get("total"))}
    if len(totals) != 1:
        return []
    total, = totals
    tracks, slots, largest = {}, {}, {}
    accepted = []
    for index, event in entries:
        track = event.get("track")
        disc, number = event.get("disc"), event.get("number")
        if not (_identity(track) and _positive(event.get("total")) and _positive(disc)
                and _positive(number) and type(event.get("offset")) is int):
            continue
        slot = disc, number
        if tracks.setdefault(track, slot) != slot or slots.setdefault(slot, track) != track:
            return []
        largest[disc] = max(largest.get(disc, 0), number)
        accepted.append((index, event["offset"], slot, total))
    # Every disc up to the highest seen requires at least one slot.
    if max(largest, default=0) + sum(n - 1 for n in largest.values()) > total:
        return []
    return accepted


def native(events):
    """Map contributing input indices to native crossings. Preserve replay-key tie order.

    The caller supplies Spotify poll rows or tags other sources with provider.
    Single-track albums can qualify here. Publication eligibility is separate.
    """
    groups = defaultdict(list)
    for index, event in enumerate(events):
        if event.get("provider", "spotify") != "spotify" or event.get("excluded") or event.get("is_local"):
            continue
        profile, album = event.get("profile"), event.get("album")
        if _identity(profile) and _identity(album):
            groups[profile, album].append((index, event))

    indices, rows = [], []
    for (profile, album), entries in groups.items():
        for index, timestamp, slot, total in _edition(entries):
            indices.append(index)
            rows.append((profile, album, album, timestamp, slot, (1, 1), total))
    contributors = {}
    crossings(rows, contributors=contributors)
    return {indices[i]: key for i, key in contributors.items()}
