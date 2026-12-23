"""Authoritative runtime rules for automatic album completion."""

# Completion uses an inclusive 48-hour window and exact 90 percent coverage.
WINDOW_US = 48 * 60 * 60 * 1_000_000
RULE_VERSION = "2"
SPOTIFY_RULE_VERSION = "spotify-1"


def required_tracks(eligible_tracks):
    """Return the minimum distinct tracks needed for coverage.

    Args:
        eligible_tracks: Number of eligible positions in the pinned reference.
    """
    return (eligible_tracks * 9 + 9) // 10


def qualifies(matched_tracks, eligible_tracks):
    """Return whether distinct credits satisfy the coverage threshold.

    Args:
        matched_tracks: Number of distinct eligible credited positions.
        eligible_tracks: Number of eligible positions in the pinned reference.
    """
    return eligible_tracks > 0 and matched_tracks >= required_tracks(eligible_tracks)


def can_start(timestamp, position, first_position, previous_end, previous_crossing):
    """Decide whether a play may start after a previous sealed prefix.

    Args:
        timestamp: Candidate play time in UTC epoch microseconds.
        position: Candidate's matched reference position.
        first_position: First eligible reference position.
        previous_end: Inclusive previous window end, or None without history.
        previous_crossing: Previous completion time, or None without history.
    """
    if previous_end is None:
        return True
    return (previous_crossing is not None and timestamp > previous_crossing and
            (timestamp > previous_end or position == first_position))
