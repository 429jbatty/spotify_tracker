"""Exact coverage and repeat policy at awkward denominator boundaries."""

import unittest

from backend.app.listening_rules import can_start, qualifies, required_tracks


class ListeningRulesTests(unittest.TestCase):
    def test_exact_integer_threshold(self):
        for eligible, required in ((1, 1), (9, 9), (10, 9), (11, 10)):
            with self.subTest(eligible=eligible):
                self.assertEqual(required_tracks(eligible), required)
                self.assertFalse(qualifies(required - 1, eligible))
                self.assertTrue(qualifies(required, eligible))
        self.assertFalse(qualifies(0, 0))

    def test_repeat_crossing_and_inclusive_end(self):
        self.assertFalse(can_start(100, (1, 1), (1, 1), 200, 100))
        self.assertFalse(can_start(200, (1, 2), (1, 1), 200, 100))
        self.assertTrue(can_start(200, (1, 1), (1, 1), 200, 100))
        self.assertTrue(can_start(201, (1, 2), (1, 1), 200, 100))
