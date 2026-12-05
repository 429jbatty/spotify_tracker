"""Check the input and immutability boundaries of counted play acquisition."""

import unittest

from backend.app.services.listening.adapters.lastfm import parse_scrobble
from backend.app.services.listening.adapters.spotify import parse_recent_play
from backend.app.services.listening.plays import (
    AcceptedPlay, OriginalPlay, PlayCandidate, RecheckOriginal, SkipReason, SkippedPlay, stable_key, validate_play,
)


NOW = 1_800_000_000_000_000


def original(payload, *, moment=NOW):
    return OriginalPlay("source-item", stable_key(["fixture", 1]), "1800000000",
                        moment, "unspecified", "second", payload)


class ListeningPlayTests(unittest.TestCase):
    def test_direct_accepted_constructor_enforces_common_rules(self):
        valid_original = original({"song": "Song"})
        for candidate in (
            PlayCandidate(valid_original, "  ", "Artist"),
            PlayCandidate(valid_original, "Song", "Artist\0"),
            PlayCandidate(valid_original, "Song", "Artist", duration_ms=True),
            PlayCandidate(valid_original, "Song", "Artist", duration_ms=0),
            PlayCandidate(original({}, moment=NOW + 3600 * 1_000_000 + 1), "Song", "Artist"),
        ):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    AcceptedPlay(candidate, now_us=NOW)
                self.assertEqual(validate_play(candidate, NOW), SkippedPlay(SkipReason.INVALID))
        with self.assertRaises(TypeError):
            AcceptedPlay(valid_original, now_us=NOW)
        with self.assertRaises(TypeError):
            AcceptedPlay(original=valid_original, title="Song", artist="Artist", now_us=NOW)

    def test_accepted_provenance_detaches_nested_values_and_preserves_native_text(self):
        payload = {"track": {"artists": [{"name": " Artist "}]}}
        metadata = {"hydration": {"names": ["Artist"]}}
        ids = {"fixture": {"track": "id"}}
        native = original(payload)
        payload["track"]["artists"][0]["name"] = "changed before validation"
        accepted = AcceptedPlay(
            PlayCandidate(native, " Song ", " Artist ", release_name=" ", played_ms=0,
                          source_metadata=metadata, supplied_ids=ids),
            now_us=NOW,
        )
        metadata["hydration"]["names"].append("changed after validation")
        ids["fixture"]["track"] = "changed after validation"
        accepted.report["source_payload"]["track"]["artists"].clear()
        native.payload["track"].clear()
        self.assertEqual((accepted.title, accepted.artist, accepted.release_name), ("Song", "Artist", None))
        self.assertEqual(accepted.report, {
            "source_payload": {"track": {"artists": [{"name": " Artist "}]}},
            "source_metadata": {"hydration": {"names": ["Artist"]}, "played_ms": 0},
            "supplied_ids": {"fixture": {"track": "id"}},
        })

    def test_replay_check_requires_valid_original_and_cannot_construct_accepted_play(self):
        with self.assertRaises(ValueError):
            RecheckOriginal(original({}, moment=0), now_us=NOW)
        recheck = RecheckOriginal(original({}), now_us=NOW)
        with self.assertRaises(TypeError):
            AcceptedPlay(recheck, now_us=NOW)

    def test_native_parsers_report_fixed_skip_reasons(self):
        for result, reason in (
            (parse_scrobble({"@attr": {"nowplaying": "true"}}, account_key="fixture"), SkipReason.NOW_PLAYING),
            (parse_scrobble({"date": {"uts": True}}, account_key="fixture"), SkipReason.INVALID),
            (parse_recent_play({"track": {"type": "episode"}}, account_key="fixture"), SkipReason.NOT_MUSIC),
            (parse_recent_play({"track": []}, account_key="fixture"), SkipReason.INVALID),
        ):
            self.assertIs(result.reason, reason)
        with self.assertRaises(ValueError):
            SkippedPlay("unbounded provider text")
        with self.assertRaises(ValueError):
            original({"nested": [{"broken": "bad\0text"}]})
