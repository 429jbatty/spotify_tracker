"""Qualification evidence, timing and identity boundaries for the offline trial."""

import unittest

from backend.app.listening_rules import WINDOW_US
from evals.matching.native_trial import native


def play(number, at=0, **changes):
    return dict({"profile": 0, "album": 0, "kind": "album", "total": 2, "track": number - 1,
                 "disc": 1, "number": number, "offset": at}, **changes)


class NativeTrialTests(unittest.TestCase):
    def test_exact_threshold_without_opener(self):
        rows = [play(i, i, total=10) for i in range(2, 11)]
        self.assertFalse(native(rows[:-1]))
        self.assertEqual(native(rows), dict.fromkeys(range(9), (0, 0, 0, 10)))

    def test_clock_sorting_and_original_indices(self):
        self.assertEqual(native([play(2, WINDOW_US), play(1), play(1, 1)]),
                         dict.fromkeys([0, 1], (0, 0, 0, WINDOW_US)))
        self.assertFalse(native([play(1), play(2, WINDOW_US + 1)]))

    def test_repeat_requires_later_first_slot(self):
        rows = [play(1), play(2, 1), play(1, 1), play(2, 2), play(1, 3), play(2, 4)]
        self.assertEqual(native(rows), {0: (0, 0, 0, 1), 1: (0, 0, 0, 1),
                                        4: (0, 0, 0, 4), 5: (0, 0, 0, 4)})

    def test_missing_or_ineligible_evidence_cannot_complete(self):
        for key in play(2):
            event = play(2)
            del event[key]
            with self.subTest(missing=key):
                self.assertFalse(native([play(1), event]))
        for changes in [dict(provider="lastfm"), dict(provider="listenbrainz"), dict(is_local=True),
                        dict(excluded=True), dict(profile=1), dict(album=1), dict(kind="single"),
                        dict(kind="compilation"), dict(disc=True), dict(total=False), dict(track=" "),
                        dict(album=False), dict(offset=1.5), dict(number=0)]:
            with self.subTest(changes=changes):
                self.assertFalse(native([play(1), dict(play(2), **changes)]))

    def test_conflicting_evidence_invalidates_one_edition_only(self):
        for conflict in [play(1, total=3), play(1, track=9), play(2, track=0),
                         play(1, kind="single"), play(3)]:
            rows = [play(1), play(2), conflict, play(1, profile=1), play(2, profile=1)]
            self.assertEqual(set(native(rows)), {3, 4})

    def test_multidisc_and_impossible_positions(self):
        self.assertEqual(set(native([play(1), play(1, disc=2, track=1)])), {0, 1})
        self.assertFalse(native([play(1), play(2, disc=2)]))
