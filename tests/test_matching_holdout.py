"""Validation-only scenarios stay independent of the regular comparison."""

import unittest

from evals.matching.fixtures import controls, holdout, real
from evals.matching.scoring import validate


class HoldoutTests(unittest.TestCase):
    def test_validation_sets_are_separate(self):
        validation = list(holdout.cases())
        validate([*controls.cases(), *real.cases(), *validation])
        self.assertEqual(len(validation), 7)
        self.assertEqual(sum(len(case.listens) for case in validation), 3)
        self.assertTrue(all(case.category == "holdout" and not case.policy for case in validation))

    def test_near_matches_change_only_the_boundary_credit(self):
        positive, *rest = holdout.cases()
        self.assertEqual(positive.plays[-1].expected, (1, 9))
        self.assertEqual(positive.listens, (1440,))
        for case in rest[:3]:
            with self.subTest(case=case.name):
                self.assertEqual(positive.reference, case.reference)
                self.assertEqual(positive.plays[:-1], case.plays[:-1])
                self.assertIsNone(case.plays[-1].expected)
                self.assertEqual(case.listens, ())
