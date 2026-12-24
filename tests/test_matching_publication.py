"""Exercise the flag through provider adapters, resolution and actual SQLite publication."""

from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from backend.app.clients import musicbrainz as mb
from evals.matching import replay as runner
from evals.matching.arrival_trial import _delayed, _scenarios
from evals.matching.fixtures.controls import GROUP, NINE, TEN, _release, _sequence
from evals.matching.publication import PRIVATE, benchmark, load_capture
from evals.matching.schema import Case
from evals.matching.upgrade_replay import clock, drain


def shorter():
    numbers = TEN[:8]
    return Case("shorter", "edition", "The verified eight-track edition omits two standard songs.",
                GROUP, _release(TEN), _sequence(numbers), (1260,), source=_release(numbers, promo=True))


@patch.dict(os.environ, SPOTIFY_NATIVE_PUBLICATION_ENABLED="true", ALBUMARY_OPERATION_LOGGING_ENABLED="false")
class PublicationTests(unittest.TestCase):
    def test_only_enable_verified_shorter_editions(self):
        case = shorter()
        with patch.dict(os.environ):
            os.environ.pop("SPOTIFY_NATIVE_PUBLICATION_ENABLED", None)
            self.assertEqual(runner.replay(case).listens, ())
        self.assertEqual(runner.replay(case).listens, ((GROUP["id"], 1260),))
        self.assertEqual(runner.replay(replace(case, group_only=True)).listens, ())
        self.assertEqual(runner.replay(replace(case, plays=case.plays[:-1])).listens, ())

    def test_shorter_and_standard_have_one_winner_in_both_arrival_orders(self):
        case = shorter()
        mirror = tuple(replace(p, seconds=p.seconds + 4) for p in _sequence(NINE, "lastfm"))
        together = replace(case, plays=tuple(sorted(case.plays + mirror, key=lambda p: p.seconds)))
        for order, expected in [(("spotify", "lastfm"), 1260), (("lastfm", "spotify"), 1444)]:
            with self.subTest(first=order[0]):
                self.assertEqual(_delayed(together, order), ((GROUP["id"], expected),))
        self.assertEqual(runner.replay(together).listens, ((GROUP["id"], 1444),))

    def test_independent_restart_qualifies_twice(self):
        case = shorter()
        repeat = tuple(replace(p, seconds=p.seconds + 1620) for p in case.plays)
        self.assertEqual(runner.replay(replace(case, plays=case.plays + repeat)).listens,
                         ((GROUP["id"], 1260), (GROUP["id"], 2880)))

    def test_one_song_mirror_and_fresh_repeat(self):
        case = dict(_scenarios())["one-track"]
        self.assertEqual(runner.replay(case).listens, ((GROUP["id"], 0),))
        for first, second in [("spotify", "lastfm"), ("lastfm", "spotify")]:
            times = _delayed(case, (first, second))
            self.assertEqual(times, ((GROUP["id"], 0 if first == "spotify" else 4),))
        later = replace(case.plays[1], seconds=185)
        self.assertEqual(runner.replay(replace(case, plays=(case.plays[0], later))).listens,
                         ((GROUP["id"], 0), (GROUP["id"], 185)))

    def test_outage_then_worker_restart_preserves_original_crossing(self):
        case = shorter()
        engine = runner.get_engine("sqlite://")
        self.addCleanup(engine.dispose)
        runner.Base.metadata.create_all(engine)
        with runner.offline_catalog(case), runner.operation("metadata_resolution"):
            with runner.Session(engine) as session:
                runner._ingest(session, case, clock(case))
                with patch.object(mb, "spotify_album_links", side_effect=mb.MetadataUnavailable("offline")):
                    runner.resolve_due_events(session, now_us=clock(case))
                self.assertEqual(runner._observe(session, case)[1], ())
            for day in (8, 16):
                with runner.Session(engine) as session:
                    drain(session, clock(case, day))
                    self.assertEqual(runner._observe(session, case)[1], ((GROUP["id"], 1260),))

    @unittest.skipUnless(PRIVATE.exists(), "private pinned capture unavailable")
    def test_frozen_november_publications(self):
        self.assertEqual(benchmark(load_capture(PRIVATE)), dict(retained=18, added=1, held=8))
