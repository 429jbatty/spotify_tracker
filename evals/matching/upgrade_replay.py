"""Replay supported timelines before and after a matcher upgrade in temporary SQLite."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.app.clients import musicbrainz as mb
from backend.app.database.models.listening import IngestionSource
from evals.matching import november, replay as runner
from evals.matching.fixtures.real import cases
from evals.matching.production import PRIVATE, PUBLIC, evaluate
from evals.matching.scoring import reference_ids


def load_capture(path):
    raw = gzip.decompress(path.read_bytes())
    if sha256(raw).hexdigest() != json.loads(PUBLIC.read_text())["sha256"]:
        raise ValueError("Unreviewed capture")
    return json.loads(raw)


def supported(data):
    events = data["feeds"]["spotify"]
    fixtures = {case.plays[0].album: case for case in cases() if case.listens}
    found = set()
    for candidate in november.compare(events)["candidates"]:
        indices = candidate["indices"]
        fingerprint = sha256(str(indices).encode()).hexdigest()[:16]
        if november.REVIEWS.get(fingerprint) != "supported":
            continue
        rows = [events[i] for i in indices]
        case = fixtures[rows[0]["release_name"]]
        if case.name == "real-no-bad-memories":
            # The last report arrived in another poll after the November crossing.
            rows = [e for e in events if (e["profile"], e["album"]) ==
                    (rows[0]["profile"], rows[0]["album"])]
            if len(rows) != 31:
                raise ValueError("Unexpected full album timeline")
        by_slot = {p.position: p for p in case.plays}
        plays = []
        for row in rows:
            play = by_slot[row["disc"], row["number"]]
            if (play.title, play.artist, play.duration_ms) != (row["title"], row["artist"], row["duration"]):
                raise ValueError(f"Fixture inputs changed for {case.name}")
            plays.append(replace(play, seconds=(row["offset"] - rows[0]["offset"]) // runner.SECOND_US))
        found.add(case.name)
        yield replace(case, plays=tuple(plays)), rows
    if len(found) != 6:
        raise ValueError("Expected six distinct supported cases")


@contextmanager
def database(directory, case, *, create):
    path = directory / (case.name + ".sqlite")
    if create == path.exists():
        raise ValueError("Unexpected upgrade database state")
    engine = runner.get_engine(f"sqlite:///{path}")
    try:
        if create:
            runner.Base.metadata.create_all(engine)
        with (
            runner.offline_catalog(case), runner.Session(engine, autoflush=False) as session,
            patch.dict(os.environ, ALBUMARY_OPERATION_LOGGING_ENABLED="false"),
            runner.operation("metadata_resolution"),
        ):
            if case.name == "real-lianne-la-havas":
                # The retained reports needed upstream text lookup.
                with patch.object(mb, "spotify_album_links", return_value=mb.Page((), True, 0)):
                    yield session
            else:
                yield session
    finally:
        engine.dispose()


def drain(session, now, user_id=None):
    for _ in range(100):
        if user_id is None:
            selected = runner.resolve_due_events(session, now_us=now).selected
        else:
            selected = runner.resolve_due_events(session, user_id=user_id, now_us=now).selected
        if not selected:
            return
        now += runner.BUDGET_RETRY_US
    raise RuntimeError("Worker did not drain")


def clock(case, days=0):
    return (runner.START + case.plays[-1].seconds + 1 + days * 86400) * runner.SECOND_US


def seed(directory, capture):
    for case, rows in supported(load_capture(capture)):
        with database(directory, case, create=True) as session:
            now = clock(case)
            runner._ingest(session, case, now)
            drain(session, now)
            decisions, listens = runner._observe(session, case)
            if listens:
                raise ValueError(f"{case.name} already qualified on the baseline")
            if case.name == "real-no-bad-memories":
                if [e["reason"] for e in decisions] != [e["reason"] for e in rows]:
                    raise ValueError("Baseline failed to reproduce the retained decisions")


def retry(directory, data):
    """Executed with the candidate checkout's application and worker imports."""
    links = {}
    result = evaluate(data, "spotify", crossing_indices=links)
    summary = november.summarize(data["feeds"]["spotify"], links)
    if (summary["review"]["paired"]["with_crossing"] != 13 or summary["projected_ambiguous"]
            or summary["review"]["supported"]["with_crossing"] != 5
            or len(set(links.values())) != 18
            or result["replay"]["lost"] or result["replay"]["moved"]):
        raise ValueError("Frozen replay lost prior evidence or has ambiguous pairings")
    events = data["feeds"]["spotify"]
    for i, (profile, group, ref, _) in links.items():
        row = events[i]
        if (profile, group, ref) != (row["profile"], data["albums"][row["ref"]]["group"], row["ref"]):
            raise ValueError("Credited play changed owner or album")
    print("Projected session overlap", summary["review"], flush=True)
    for case, _ in supported(data):
        with database(directory, case, create=False) as session:
            drain(session, clock(case, 8))
            decisions, listens = runner._observe(session, case)
            actual = [tuple(e.get("matched_position") or ()) for e in decisions]
            if actual != [p.expected or () for p in case.plays]:
                raise ValueError(f"Unexpected placements for {case.name}")
            ids = reference_ids(case)
            credits = set()
            crossing = None
            for play, info in zip(case.plays, decisions, strict=True):
                if not play.expected:
                    continue
                if (info.get("reference_recording_mbid") != ids[play.expected]
                        or info.get("reference_release_mbid") != case.reference["id"]):
                    raise ValueError(f"Wrong recording or reference for {case.name}")
                credits.add(play.expected)
                if crossing is None and 10 * len(credits) >= 9 * len(ids):
                    crossing = play.seconds
            if listens != ((case.group["id"], crossing),):
                raise ValueError(f"Expected one correct listen for {case.name}")
            listen_id = session.scalars(runner.select(runner.ListeningAlbumListen.id)).one()
            session.rollback()
            now = clock(case, 16)
            items = [runner.validate_play(runner._parse(case, p), now) for p in case.plays]
            with runner.listening_write(session):
                source = session.scalars(runner.select(IngestionSource)).one()
                runner.stage_acquisition(session, runner.SourceSnapshot.capture(source),
                                         runner.AcquisitionBatch(items), now_us=now, checkpoint={})
            drain(session, now)
            if (runner._observe(session, case)[1] != listens or
                    session.scalars(runner.select(runner.ListeningAlbumListen.id)).one() != listen_id):
                raise ValueError(f"Listen changed on redelivery for {case.name}")
            print(case.name, len(actual), "reports,", len(set(actual) - {()}), "slots, 0 -> 1 -> 1")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True, help="Trusted PR 2 checkout")
    args = parser.parse_args()
    with TemporaryDirectory() as directory:
        seed(Path(directory), PRIVATE)
        # A fresh interpreter loads the candidate's entire backend against the same files.
        script = Path(__file__).resolve()
        subprocess.run(
            [sys.executable, "-c", "from upgrade_replay import run_candidate; run_candidate()",
             directory, str(PRIVATE)],
            cwd=args.candidate, check=True, env={**os.environ, "PYTHONPATH": str(script.parent)},
        )


def run_candidate():
    # These two diagnostics live alongside this script on the evaluation branch.
    from arrival_trial import arrival_results
    from native_trial import native

    data = load_capture(Path(sys.argv[2]))
    events = data["feeds"]["spotify"]
    evidence = native(events)
    overlap = november.summarize(events, evidence)
    if (len(set(evidence.values())) != 27 or overlap["projected_ambiguous"]
            or any(row["sessions"] != row["with_crossing"] for row in overlap["review"].values())):
        raise ValueError("Native detection differs from reviewed November sessions")
    print("Offline native detection paired with all 27 November candidates")
    retry(Path(sys.argv[1]), data)
    for row in arrival_results():
        if row["policy"]:
            print("Open policy", row["name"], row["actual"], "vs", row["expected"])
        elif not row["matches"]:
            raise ValueError(f"Incorrect mixed-source result: {row}")
    print("Mixed-source gates passed")


if __name__ == "__main__":
    main()
