"""Estimate threshold crossings from credited plays in an isolated source sample."""

from collections import defaultdict

from backend.app.services.listening.qualification import Credit, qualify


def crossings(rows, *, contributors=None):
    """Return (profile, group, release, timestamp_us) for each qualifying prefix.

    Pass one provider at a time, with ties in replay-key order. Each release
    uses a fixed reference. No legacy history or pre-existing attempts apply.
    """
    timelines = defaultdict(list)
    for index, (profile, group, release, timestamp, position, first, count) in enumerate(rows):
        timelines[profile, group, release, first, count].append(Credit(index, timestamp, position))

    result = set()
    for (profile, group, release, first, count), timeline in timelines.items():
        timeline.sort(key=lambda credit: credit.time_us)
        for prefix in qualify(timeline, total=count, first=first):
            key = profile, group, release, prefix.crossing_us
            result.add(key)
            if contributors is not None:
                for index in prefix.event_ids:
                    contributors[index] = key
    return result
