"""Keep known failures distinct from synthetic controls and unsettled policy."""

from contextlib import redirect_stdout
from io import StringIO
import unittest

from evals.matching.fixtures import controls, real
from evals.matching.report import display, summarize
from evals.matching.schema import Outcome
from evals.matching.scoring import reference_ids, score


def _result(case, matched):
    tracks = reference_ids(case)
    events = tuple({
        "matched_position": play.expected,
        "reference_recording_mbid": tracks[play.expected],
        "reference_release_mbid": case.reference["id"],
        "group_mbid": case.group["id"],
    } if matched and play.expected else {} for play in case.plays)
    listens = tuple((case.group["id"], stamp) for stamp in case.listens) if matched else ()
    return score(case, Outcome(events, listens, {}, 1))


class MatchingReportTests(unittest.TestCase):
    def setUp(self):
        failure = next(c for c in real.cases() if not c.policy and c.listens)
        control = next(c for c in controls.cases() if not c.policy and c.listens)
        policy = next(c for c in real.cases() if c.policy)
        self.results = [_result(failure, False), _result(control, True), _result(policy, True)]
        self.summary = summarize(self.results)

    def test_policy_excluded_and_existing_aggregate_preserved(self):
        groups = self.summary["by_benchmark"]
        known = groups["known_failures"]
        checks = groups["regression_controls"]
        self.assertEqual((known["cases"], checks["cases"]), (1, 1))
        self.assertGreater(self.summary["policy"]["correct"], 0)
        self.assertEqual(known["scored"]["correct"], 0)
        self.assertGreater(known["scored"]["false_negative"], 0)
        self.assertEqual(checks["scored"]["missed"], 0)
        self.assertGreater(checks["scored"]["true_positive"], 0)
        for key, total in self.summary["scored"].items():
            self.assertEqual(total, known["scored"][key] + checks["scored"][key])

    def test_headlines_show_separate_recall(self):
        output = StringIO()
        with redirect_stdout(output):
            display(self.results, self.summary, [], False)
        known, controls_text = output.getvalue().split("Regression controls")
        self.assertIn("Known failures", known)
        self.assertEqual(known.count("recall 0.0%"), 2)
        self.assertEqual(controls_text.count("recall 100.0%"), 2)
        self.assertEqual(output.getvalue().count("Track precision"), 2)
