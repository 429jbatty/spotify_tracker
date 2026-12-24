"""Stable per-play comparisons. Timing is deliberately excluded from regression gates."""

from collections import Counter


def _track(case, event):
    status = event["result"]
    if status == "wrong":
        return f"wrong: {event['group']} {event['reference']} {event['position']} {event['recording']}"
    if status == "missed" and event["group"] != case["group"]:
        return "missing group" if event["group"] is None else f"wrong group: {event['group']}"
    return status


def _rank(status):
    if status in ("correct", "withheld"):
        return 3
    if status == "missed":
        return 2
    if status == "missing group":
        return 1
    return 0


def snapshot(results, revision):
    return {
        "format": 1, "revision": revision,
        "cases": {
            r["name"]: {
                "fingerprint": r["fingerprint"],
                "tracks": [_track(r, e) for e in r["events"]],
                "listens": r["listens"], "requests": sum(r["requests"].values()),
            } for r in results
        },
    }


def compare(results, baseline):
    """Fail on individual regressions even when another scenario improves."""
    if baseline.get("format") != 1 or not baseline.get("cases"):
        raise ValueError("Invalid matching baseline")
    previous = baseline["cases"]
    changes = []
    for name in sorted(previous.keys() - {r["name"] for r in results}):
        changes.append(("FAIL", name, "scenario removed"))
    for case in results:
        name = case["name"]
        old = previous.get(name)
        if not old or old["fingerprint"] != case["fingerprint"]:
            changes.append(("FAIL", name, "new or changed fixture needs review"))
            continue
        gate = "REVIEW" if case["policy"] else "FAIL"
        for before, event in zip(old["tracks"], case["events"], strict=True):
            after = _track(case, event)
            if before != after:
                worse = _rank(after) <= _rank(before)
                changes.append((gate if worse else "IMPROVED", name,
                                f"{event['seconds']}s {event['title']}: {before} -> {after}"))
        expected = Counter((case["group"], t) for t in case["expected_listens"])
        prior = Counter(map(tuple, old["listens"]))
        now = Counter(map(tuple, case["listens"]))
        if prior != now:
            worse = (expected & prior) - now or (now - expected) - (prior - expected)
            changes.append((gate if worse else "IMPROVED", name,
                            f"listens {old['listens']} -> {case['listens']}"))
        calls = sum(case["requests"].values())
        if calls != old["requests"]:
            changes.append(("INFO", name, f"provider calls {old['requests']} -> {calls}"))
    return changes
