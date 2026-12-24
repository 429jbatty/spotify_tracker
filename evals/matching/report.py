"""Display evaluation quality separately from noisy local performance measurements."""

from collections import Counter, defaultdict

from .scoring import totals


def _ratio(n, d):
    return f"{n / d:.1%}" if d else "n/a"


def _line(label, counts):
    tracks = [counts[k] for k in ("correct", "wrong", "missed", "withheld")]
    albums = [counts[k] for k in ("true_positive", "false_positive", "false_negative")]
    return f"{label:<22}" + "".join(f"{value:>8}" for value in tracks + albums)


def _group(results, key):
    groups = defaultdict(list)
    for case in results:
        groups[case[key]].append(case)
    return {label: totals(items) for label, items in sorted(groups.items())}


def _breakdown(cases):
    return {
        "cases": len(cases),
        "plays": sum(len(case["events"]) for case in cases),
        "scored": totals(cases),
        "by_provider": _group(cases, "provider"),
        "by_category": _group(cases, "category"),
    }


def summarize(results):
    gated = [case for case in results if not case["policy"]]
    calls = Counter()
    for case in results:
        calls.update(case["requests"])
    return {
        **_breakdown(gated),
        "by_benchmark": {
            "known_failures": _breakdown([c for c in gated if c["name"].startswith("real-")]),
            "regression_controls": _breakdown([c for c in gated if not c["name"].startswith("real-")]),
        },
        "policy": totals([case for case in results if case["policy"]]),
        "provider_calls": dict(calls),
        "elapsed_ms": round(sum(c["elapsed_ms"] for c in results), 2),
    }


def _display_benchmark(title, summary):
    print(f"\n{title}  |  {summary['cases']} scored cases, {summary['plays']} plays")
    print(f"{'Scored cases':<22}   Right   Wrong  Missed    Held      TP      FP      FN")
    for label, counts in summary["by_provider"].items():
        print(_line(label, counts))
    all_counts = summary["scored"]
    print(_line("Total", all_counts))
    correct = all_counts["correct"]
    expected = all_counts["expected_credits"]
    print(f"Release group identified on {all_counts['groups_identified']}/{expected} expected credits")
    tp = all_counts["true_positive"]
    print("Track precision", _ratio(correct, correct + all_counts["wrong"]),
          " recall", _ratio(correct, expected))
    print("Album precision", _ratio(tp, tp + all_counts["false_positive"]),
          " recall", _ratio(tp, tp + all_counts["false_negative"]))


def display(results, summary, changes, verbose):
    print("Offline matching evaluation  |  positions and album listens")
    benchmarks = summary["by_benchmark"]
    _display_benchmark("Known failures", benchmarks["known_failures"])
    _display_benchmark("Regression controls", benchmarks["regression_controls"])
    if any(r["policy"] for r in results):
        print()
        print(_line("Policy (unscored)", summary["policy"]))
    print(f"\n{len(results)} cases, {sum(len(r['events']) for r in results)} plays, "
          f"{summary['elapsed_ms']:.0f} ms replay, {sum(summary['provider_calls'].values())} client calls")
    print("  " + ", ".join(f"{k}={v}" for k, v in sorted(summary["provider_calls"].items())))
    print("\nCases with gaps and policy probes" if not verbose else "\nAll scenarios")
    for r in results:
        counts = totals([r])
        if verbose or r["policy"] or any(counts[k] for k in ("wrong", "missed", "false_positive", "false_negative")):
            label = " [policy]" if r["policy"] else ""
            print(f"  {r['name']}{label}  missed={counts['missed']} wrong={counts['wrong']} "
                  f"listens={len(r['listens'])}/{len(r['expected_listens'])} "
                  f"FP={r['false_positive']} FN={r['false_negative']}")
            if verbose:
                print(f"    {r['rationale']}")
                for event in r["events"]:
                    if event["result"] in ("wrong", "missed"):
                        print(f"    {event['seconds']}s {event['title']}  {event['reason']}  "
                              f"{event['position']} (expected {event['expected_position']})")
    for level, name, message in changes:
        print(f"{level}  {name}  {message}")
