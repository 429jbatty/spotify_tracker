"""Historical decisions remain independent of the current completion policy."""

import unittest

from evals.matching.november import compare


def play(track, at, *, batch=None, profile=1, album="A", total=2, kind="album", published=None):
    return dict(profile=profile, offset=at, batch=batch if batch is not None else at,
                album=album, track=track, total=total, kind=kind, published=published)


class NovemberTests(unittest.TestCase):
    def test_distinct_tracks_first_total_and_threshold_at_poll_end(self):
        events = [play(i, i, total=10, batch=11) for i in range(8)]
        events.append(play(7, 8, total=8, batch=11))
        self.assertEqual(compare(events)["candidates"], [])
        events += [play(8, 9, batch=11), play(8, 10, batch=11)]
        [candidate] = compare(events[::-1])["candidates"]
        self.assertEqual(candidate, dict(indices=list(reversed(range(11))), distinct=9, total=10,
                                         published=[], status="november_only"))

    def test_inactivity_clock_uses_receipt_time_and_repeats(self):
        gap = 48 * 3600 * 1_000_000
        events = [play(1, 0), play(1, gap), play(2, gap + 1, batch=2 * gap)]
        self.assertEqual(compare(events)["november_only"], 1)
        events[-1]["batch"] += 1
        self.assertEqual(compare(events)["november_only"], 0)

    def test_watermark_includes_singles_and_allows_ties_in_same_poll(self):
        events = [play(0, 0, kind="single", total=1, published=0),
                  play(1, 0, batch=1), play(1, 2), play(2, 2)]
        result = compare(events)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["current_only"], 1)
        self.assertEqual([s["indices"] for s in result["candidates"]], [[2, 3]])

    def test_latest_fifty_and_album_isolation(self):
        events = [play(i, i, batch=51, album="B" if i == 0 else "A", total=1) for i in range(51)]
        result = compare(events)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual([s["distinct"] for s in result["candidates"]], [50])

    def test_profile_scoped_repeat_pairing(self):
        events = [play(i, i, profile=p, published=i // 2) for p in (1, 2) for i in range(4)]
        result = compare(events)
        self.assertEqual(result["current"], 4)
        self.assertEqual(result["paired"], 4)
        self.assertEqual(result["ambiguous"], 0)

    def test_neither_overlap_direction_can_double_count(self):
        events = [play(i, i, published=key) for i, key in enumerate([1, 1, 1, None, 2, 3])]
        result = compare(events)
        self.assertEqual(result["current_only"], 0)
        self.assertEqual(result["paired"], 0)
        self.assertEqual(result["ambiguous"], 3)

    def test_review_matches_membership_and_scopes_projected_crossings(self):
        from hashlib import sha256
        from unittest.mock import patch
        from evals.matching.november import summarize

        events = [play(i, i, published=0 if i < 2 else None) for i in range(4)]
        key = sha256(b"[2, 3]").hexdigest()[:16]
        with patch("evals.matching.november.REVIEWS", {key: "supported"}):
            before = summarize(events, {0: "A", 1: "A"})
            self.assertEqual(before["review"]["paired"]["with_crossing"], 1)
            self.assertEqual(before["review"]["supported"]["with_crossing"], 0)
            after = summarize(events, {0: "A", 1: "A", 2: "B", 3: "B"})
            self.assertEqual(after["review"]["supported"]["with_crossing"], 1)
            ambiguous = summarize(events, {0: "A", 3: "A"})
            self.assertEqual(ambiguous["projected_ambiguous"], 2)
            self.assertEqual(ambiguous["review"]["supported"]["with_crossing"], 0)
