"""Proposed detection policy, independent of permission to publish."""

import unittest

from evals.matching.arrival_trial import arrival_results
from evals.matching.native_trial import native
from evals.matching.november import compare
from evals.matching.upgrade_replay import PRIVATE, load_capture, supported

HOUR = 3600_000_000


def report(track, hour, **changes):
    return dict(dict(track=track, disc=1, number=track, total=3, kind="album",
                     album=1, profile=1, offset=hour * HOUR, batch=hour * HOUR,
                     published=None), **changes)


def fixed_qualifies(events):
    """Original fixed-window comparator for one ordered three-track session."""
    start = None
    for event in events:
        if start is None or event["offset"] > start + 48 * HOUR:
            start = event["offset"]
            tracks = set()
        tracks.add(event["track"])
        if len(tracks) == 3:
            return True
    return False


class ParityTests(unittest.TestCase):
    def test_window_policy_is_a_separate_decision(self):
        for plays, expected in [
            ([(1, 0), (2, 24), (3, 48)], (True, True, True)),
            ([(1, 0), (1, 24), (2, 40), (3, 49)], (False, True, True)),
            ([(1, 0), (2, 30), (3, 60)], (False, False, True)),
            ([(1, 0), (2, 49), (3, 50)], (False, False, False)),
        ]:
            events = [report(n, h) for n, h in plays]
            with self.subTest(plays=plays):
                self.assertEqual((fixed_qualifies(events), bool(native(events)),
                                  bool(compare(events)["candidates"])), expected)

    def test_unidentified_edition_can_qualify_without_claiming_a_publication(self):
        events = [report(n, n, reason="provider_unavailable") for n in (1, 2, 3)]
        self.assertEqual(set(native(events)), {0, 1, 2})
        self.assertTrue(all(e["published"] is None for e in events))
        for replacement in (dict(album=2), dict(provider="lastfm"), dict(excluded=True)):
            self.assertFalse(native([*events[:2], dict(events[2], **replacement)]))

    def test_mixed_contributions_and_restarts_in_all_orders(self):
        rows = arrival_results()
        self.assertEqual(len([r for r in rows if r["policy"]]), 3)
        scored = [r for r in rows if not r["policy"]]
        self.assertEqual(len(scored), 12)
        self.assertEqual([r for r in scored if not r["matches"]], [])

    @unittest.skipUnless(PRIVATE.exists(), "private pinned capture unavailable")
    def test_supported_inputs_and_full_album_tail(self):
        cases = dict((case.name, len(rows)) for case, rows in supported(load_capture(PRIVATE)))
        self.assertEqual(cases["real-no-bad-memories"], 31)
        self.assertEqual(len(cases), 6)

    @unittest.skipUnless(PRIVATE.exists(), "private pinned capture unavailable")
    def test_shadow_preserves_frozen_membership_and_crossing_times(self):
        from evals.matching.shadow import benchmark

        result = benchmark(load_capture(PRIVATE))
        self.assertEqual(result, dict(plays=1026, shadow=27, contributors=326, november=27,
                                      paired_november=27, projected_standard=18, paired_standard=18))
