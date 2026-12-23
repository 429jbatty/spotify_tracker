"""Check source-isolated window estimates against album completion rules."""

import unittest

from backend.app.listening_rules import WINDOW_US
from evals.matching.windows import crossings


def credit(timestamp, track, *, count=2, key=("p", "g", "r")):
    return (*key, timestamp, (1, track), (1, 1), count)


class WindowTests(unittest.TestCase):
    def test_distinct_positions_in_timestamp_order(self):
        rows = [credit(i, i, count=10) for i in range(1, 10)]
        rows.append(credit(3, 1, count=10))
        self.assertEqual(crossings(reversed(rows)), {("p", "g", "r", 9)})

    def test_inclusive_window(self):
        self.assertEqual(crossings([credit(0, 1), credit(WINDOW_US, 2)]), {("p", "g", "r", WINDOW_US)})
        self.assertEqual(crossings([credit(0, 1), credit(WINDOW_US + 1, 2)]), set())

    def test_rolling_credits_survive_an_expired_opener(self):
        rows = [credit(t, n, count=3) for t, n in
                [(0, 1), (1, 2), (2, 1), (3, 2), (WINDOW_US + 1, 3)]]
        links = {}
        crossing, = crossings(rows, contributors=links)
        self.assertEqual(crossing[-1], WINDOW_US + 1)
        self.assertEqual(set(links), {1, 2, 4})

    def test_restart_inside_previous_window_requires_later_first_position(self):
        rows = [credit(0, 1), credit(1, 2), credit(1, 1), credit(2, 2), credit(3, 1), credit(4, 2)]
        self.assertEqual(crossings(rows), {("p", "g", "r", 1), ("p", "g", "r", 4)})

    def test_restart_after_previous_window_allows_any_position(self):
        rows = [credit(0, 1), credit(1, 2), credit(WINDOW_US + 1, 2), credit(WINDOW_US + 2, 1)]
        self.assertEqual(crossings(rows), {("p", "g", "r", 1), ("p", "g", "r", WINDOW_US + 2)})

    def test_isolate_profiles_groups_and_releases(self):
        others = [("other", "g", "r"), ("p", "other", "r"), ("p", "g", "other")]
        self.assertEqual(crossings([credit(0, 1), *(credit(1, 2, key=k) for k in others)]), set())

    def test_credit_links_preserve_input_indices_and_ignore_repeats(self):
        links = {}
        result = crossings([credit(3, 2), credit(1, 1), credit(2, 1)], contributors=links)
        crossing, = result
        self.assertEqual(links, {0: crossing, 1: crossing})
