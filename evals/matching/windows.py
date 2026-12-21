"""Estimate threshold crossings from credited plays in an isolated source sample."""

from collections import defaultdict

from backend.app.listening_rules import WINDOW_US, can_start, qualifies


def crossings(rows):
    """Return (profile, group, release, timestamp_us) for each qualifying prefix.

    Pass one provider at a time, with ties in replay-key order. Each release
    uses a fixed reference. No legacy history or pre-existing attempts apply.
    """
    timelines = defaultdict(list)
    for profile, group, release, timestamp, position, first, count in rows:
        timelines[profile, group, release].append((timestamp, position, first, count))

    result = set()
    for key, timeline in timelines.items():
        previous_end = previous_crossing = window_end = None
        credits = set()
        for timestamp, position, first, count in sorted(timeline, key=lambda row: row[0]):
            if window_end is None or timestamp > window_end:
                if not can_start(timestamp, position, first, previous_end, previous_crossing):
                    continue
                credits.clear()
                window_end = timestamp + WINDOW_US
            credits.add(position)
            if qualifies(len(credits), count):
                result.add((*key, timestamp))
                previous_end, previous_crossing = window_end, timestamp
                window_end = None
    return result
