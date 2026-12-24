"""Checks for the offline evaluator, independent of the current production score."""

from dataclasses import replace
import socket
import unittest

from backend.app.clients import musicbrainz
from evals.matching.baseline import compare, snapshot
from evals.matching.fixtures import controls, real
from evals.matching.provider import MissingResponse, offline_catalog
from evals.matching.replay import replay
from evals.matching.schema import Outcome
from evals.matching.scoring import reference_ids, score, validate


class EvaluationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {case.name: case for case in controls.cases()}
        cls.case = cls.cases["exact-threshold"]
        cls.correct = Outcome(tuple({
            "matched_position": play.expected,
            "reference_recording_mbid": reference_ids(cls.case)[play.expected],
            "reference_release_mbid": cls.case.reference["id"],
            "group_mbid": cls.case.group["id"],
        } for play in cls.case.plays), ((cls.case.group["id"], 1440),), {}, 1)

    def test_real_catalog_labels_use_independent_release_positions(self):
        for case in real.cases():
            with self.subTest(case=case.name):
                reference = reference_ids(case)
                source = reference_ids(replace(case, reference=case.source or case.reference))
                for play in case.plays:
                    if play.provider != "spotify" or case.group_only:
                        continue
                    recording = source[play.position]
                    if play.expected:
                        self.assertEqual(recording, reference[play.expected])
                    else:
                        self.assertNotIn(recording, reference.values())

    def test_unknown_call_invalidates_replay_even_if_error_is_caught(self):
        with self.assertRaisesRegex(MissingResponse, "album_release"):
            with offline_catalog(self.case):
                with self.assertRaises(MissingResponse):
                    musicbrainz.album_release("unrecorded")

    def test_no_network_and_patches_are_scoped(self):
        original = socket.getaddrinfo
        with self.assertRaisesRegex(MissingResponse, "Network"):
            with offline_catalog(self.case):
                socket.getaddrinfo("example.invalid", 443)
        self.assertIs(socket.getaddrinfo, original)

    def test_changing_only_labels_cannot_change_replay(self):
        first = replay(self.case)
        other = replace(self.case, listens=(),
                        plays=tuple(replace(p, expected=None) for p in self.case.plays))
        second = replay(other)
        self.assertEqual(first.events, second.events)
        self.assertEqual(first.listens, second.listens)
        self.assertEqual(first.requests, second.requests)
        self.assertTrue(first.requests)

    def test_bad_or_duplicate_labels_fail_validation(self):
        invalid = replace(self.case.plays[0], expected=(1, 99))
        with self.assertRaisesRegex(ValueError, "unknown expected"):
            validate([replace(self.case, plays=(invalid,), listens=())])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            validate([self.case, self.case])

    def test_correct_slot_alone_does_not_prove_identity(self):
        for key in ("group_mbid", "reference_release_mbid", "reference_recording_mbid"):
            with self.subTest(key=key):
                events = ({**self.correct.events[0], key: "another"}, *self.correct.events[1:])
                actual = score(self.case, replace(self.correct, events=events))
                self.assertEqual(actual["events"][0]["result"], "wrong")

    def test_improvement_cannot_hide_a_regression_on_another_play(self):
        def missed(i):
            events = list(self.correct.events)
            events[i] = {}
            return score(self.case, replace(self.correct, events=tuple(events)))
        changes = compare([missed(1)], snapshot([missed(0)], "test"))
        self.assertCountEqual([level for level, *_ in changes], ["FAIL", "IMPROVED"])

    def test_known_miss_can_improve_but_new_false_credit_fails(self):
        missing = replace(self.correct, events=({}, *self.correct.events[1:]))
        baseline = snapshot([score(self.case, missing)], "test")
        self.assertEqual(compare([score(self.case, self.correct)], baseline)[0][0], "IMPROVED")
        wrong = ({**self.correct.events[0], "matched_position": [1, 2]}, *self.correct.events[1:])
        self.assertEqual(compare([score(self.case, replace(missing, events=wrong))], baseline)[0][0], "FAIL")

    def test_duplicates_and_wrong_crossings_are_not_true_positives(self):
        baseline = snapshot([score(self.case, self.correct)], "test")
        duplicate = replace(self.correct, listens=self.correct.listens * 2)
        actual = score(self.case, duplicate)
        self.assertEqual((actual["true_positive"], actual["false_positive"]), (1, 1))
        self.assertEqual(compare([actual], baseline)[0][0], "FAIL")
        early = replace(self.correct, listens=((self.case.group["id"], 1260),))
        actual = score(self.case, early)
        self.assertEqual((actual["false_positive"], actual["false_negative"]), (1, 1))
        self.assertEqual(compare([actual], baseline)[0][0], "FAIL")

    def test_policy_only_does_not_gate_but_deleted_cases_do(self):
        policy = replace(self.case, policy=True)
        baseline = snapshot([score(policy, self.correct)], "test")
        changed = score(policy, replace(self.correct, listens=()))
        self.assertEqual(compare([changed], baseline)[0][0], "REVIEW")
        self.assertEqual(compare([], baseline)[0][0], "FAIL")
        self.assertEqual(compare([score(self.case, self.correct)], baseline)[0][0], "FAIL")


class NovemberRecoveryTests(unittest.TestCase):
    def test_supported_album_sessions_keep_their_credits_and_exact_crossings(self):
        fixtures = {case.name: case for case in real.cases()}
        for album in ("no-bad-memories", "zeppelin-iv", "carnegie-hall", "velvet-underground",
                      "black-messiah", "lianne-la-havas"):
            with self.subTest(album=album):
                case = fixtures["real-" + album]
                result = score(case, replay(case))
                self.assertEqual(result["true_positive"], 1)
                self.assertEqual(result["false_positive"], 0)
                self.assertEqual(result["false_negative"], 0)
                for event in result["events"]:
                    self.assertIn(event["result"], ("correct", "withheld"), event["title"])
