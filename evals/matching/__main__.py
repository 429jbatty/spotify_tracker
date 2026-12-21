"""Run the committed offline suite or capture a separate baseline for review."""

import argparse
import json
from pathlib import Path
import subprocess

from .baseline import compare, snapshot
from .fixtures import controls, real
from .production import PRIVATE, PUBLIC, display_production, load_production
from .replay import replay
from .report import display, summarize
from .scoring import score, validate


BASELINE = Path(__file__).with_name("baseline.json")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", type=Path, default=BASELINE, help="compare with this snapshot")
    mode.add_argument("--snapshot", type=Path, help="capture full suite to a NEW file, without comparing")
    parser.add_argument("--json", type=Path, help="write detailed outcomes and changes")
    parser.add_argument("--verbose", action="store_true", help="include each case and every placement error")
    parser.add_argument("--production", type=Path, help="require the pinned private production capture")
    args = parser.parse_args(argv)
    protected = {p.resolve() for p in (PUBLIC, PRIVATE, args.production) if p}
    if any(p and p.resolve() in protected for p in (args.json, args.snapshot)):
        parser.error("Cannot overwrite production inputs")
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
    production = load_production(args.production or PRIVATE, required=args.production is not None)
    summary["by_benchmark"]["production"] = production
    display_production(production)
    display(results, summary, changes, args.verbose)
    if args.json:
        report = {
            "baseline_revision": None if args.snapshot else baseline["revision"],
            "summary": summary, "cases": results, "changes": changes,
        }
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if not args.snapshot:
        failed = sum(level == "FAIL" for level, *_ in changes)
        print(f"Baseline comparison: {len(changes)} changes, {failed} regressions or fixture changes")
        return int(bool(failed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
