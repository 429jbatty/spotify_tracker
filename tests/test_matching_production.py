"""Production data never enters these tests or the committed fixtures."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.app.services.listening.plays import stable_key
from backend.app.services.metadata.reference import reference_from_release
from evals.matching.fixtures import real
from evals.matching.production import evaluate, load_production


class ProductionTests(unittest.TestCase):
    def setUp(self):
        case = next(c for c in real.cases() if c.name == "real-no-bad-memories")
        ref = reference_from_release(case.reference)
        track = ref.tracklist["media"][0]["tracks"][0]
        album = dict(group=case.group["id"], artist=track["artist"], tracks=ref.tracklist)
        self.event = dict(profile=0, offset=0, reason="position_not_established", excluded=False,
                          title=track["title"], artist=track["artist"], duration=track["duration_ms"],
                          reported=[1, 1], recording=None, native=False, ref=ref.release_mbid,
                          digest=stable_key(ref.tracklist).hex(), source=ref.release_mbid,
                          position=None, album_basis="verified_provider")
        self.data = {"feeds": {"spotify": [self.event]}, "albums": {ref.release_mbid: album},
                     "sources": {}, "published": {"spotify": 0}}

    def test_recompute_instead_of_trusting_stored_position(self):
        self.data["feeds"]["spotify"].extend([
            dict(self.event, reason="matched_position", position=[1, 2]),
            dict(self.event, reason="matched_position", position=[1, 1], title="Unrelated"),
            dict(reason="non_album_group", position=[1, 1], profile=0),
            dict(reason="provider_unavailable", position=None, profile=0),
        ])
        stats = evaluate(self.data, "spotify")
        self.assertEqual((stats["plays"], stats["album_positions"], stats["any_positions"]), (5, 2, 3))
        replay = stats["replay"]
        self.assertEqual((replay["gained"], replay["lost"], replay["moved"]), (1, 1, 1))

    def test_missing_evidence_cannot_be_relaxed(self):
        self.data["feeds"]["spotify"] = [dict(self.event, source="absent"), dict(self.event, digest="old")]
        replay = evaluate(self.data, "spotify")["replay"]
        self.assertEqual((replay["replayed"], replay["missing_source"], replay["reference_changed"]), (0, 1, 1))

    def test_private_capture_optional_and_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing"
            result = load_production(path)
            self.assertEqual(result["mode"], "snapshot only")
            with self.assertRaises(FileNotFoundError):
                load_production(path, required=True)
            with patch("evals.matching.production.benchmark", return_value={"sha256": "changed"}):
                with self.assertRaises(ValueError):
                    load_production(path, required=True)
        for stats in result["providers"].values():
            self.assertEqual(sum(stats["reasons"].values()), stats["plays"])
            self.assertEqual(stats["reasons"]["matched_position"], stats["album_positions"])
            replay = stats["replay"]
            self.assertEqual(sum(replay[k] for k in ("replayed", "outside_album_replay",
                                                       "reference_changed", "missing_source")), stats["plays"])
            self.assertEqual(set(stats), {"plays", "profiles", "album_positions", "any_positions",
                                          "reasons", "published", "replay", "crossings"})
            for section in ("reasons", "replay", "crossings"):
                self.assertTrue(all(type(n) is int for n in stats[section].values()))
