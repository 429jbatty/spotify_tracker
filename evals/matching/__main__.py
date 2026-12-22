"""Run the committed offline suite or capture a separate baseline for review."""

import argparse
import json
from pathlib import Path
import subprocess
from time import perf_counter

from .baseline import compare, snapshot
from .fixtures import controls, holdout, real
from .production import PRIVATE, PUBLIC, display_production, load_production
from .replay import replay
from .report import display, summarize
from .scoring import score, validate


HOLDOUT = Path(__file__).with_name("holdout.json")
BASELINE = Path(__file__).with_name("baseline.json")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", type=Path, default=BASELINE, help="compare with this snapshot")
    mode.add_argument("--snapshot", type=Path, help="capture full suite to a NEW file, without comparing")
    parser.add_argument("--json", type=Path, help="write detailed outcomes and changes")
    parser.add_argument("--verbose", action="store_true", help="include each case and every placement error")
    parser.add_argument("--production", type=Path, help="require the pinned private production capture")
    parser.add_argument("--holdout", action="store_true", help="also run the separate validation baseline")
    args = parser.parse_args(argv)
    if args.holdout and args.snapshot:
        parser.error("Holdout validation runs separately from baseline capture")
    protected = {p.resolve() for p in (PUBLIC, PRIVATE, HOLDOUT, args.production) if p}
    if any(p and p.resolve() in protected for p in (args.json, args.snapshot)):
        parser.error("Cannot overwrite evaluation inputs")
    if args.json and args.json.resolve() in {p.resolve() for p in (BASELINE, args.baseline, args.snapshot) if p}:
        parser.error("Report path cannot be a baseline file")
    cases = [*controls.cases(), *real.cases()]
    validate(cases)
    results = []
    for case in cases:
        try:
            results.append(score(case, replay(case)))
        except Exception as exc:
            raise RuntimeError(f"Could not evaluate {case.name}: {exc}") from exc
    summary = summarize(results)
    if args.snapshot:
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        with args.snapshot.open("x", encoding="utf-8") as stream:
            json.dump(snapshot(results, revision), stream, indent=2)
            stream.write("\n")
        changes = []
        print(f"Captured {args.snapshot} at {revision}. No baseline comparison performed.")
    else:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        print(f"Baseline {baseline['revision']}")
        changes = compare(results, baseline)
    start = perf_counter()
    production = load_production(args.production or PRIVATE, required=args.production is not None)
    production["elapsed_ms"] = round((perf_counter() - start) * 1000, 2)
    summary["by_benchmark"]["production"] = production
    display_production(production)
    display(results, summary, changes, args.verbose)
    if args.holdout:
        validation = list(holdout.cases())
        validate(validation)
        checks = [score(case, replay(case)) for case in validation]
        previous = json.loads(HOLDOUT.read_text(encoding="utf-8"))
        differences = compare(checks, previous)
        summary["holdout"] = summarize(checks)["scored"]
        summary["holdout_elapsed_ms"] = round(sum(r["elapsed_ms"] for r in checks), 2)
        summary["holdout_revision"] = previous["revision"]
        counts = summary["holdout"]
        print(f"\nValidation only  |  {len(checks)} cases, "
              f"{counts['correct']}/{counts['expected_credits']} correct credits, "
              f"{counts['wrong']} wrong, {counts['true_positive']} correct listens, "
              f"{counts['false_negative']} missed, {counts['false_positive']} extra")
        for level, name, message in differences:
            print(f"{level}  {name}  {message}")
        changes.extend(differences)
    if args.json:
        report = {
            "baseline_revision": None if args.snapshot else baseline["revision"],
            "summary": summary, "cases": results, "changes": changes,
            "holdout": checks if args.holdout else [],
        }
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not args.snapshot:
        failed = sum(level == "FAIL" for level, *_ in changes)
        print(f"Baseline comparison: {len(changes)} changes, {failed} regressions or fixture changes")
        return int(bool(failed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
