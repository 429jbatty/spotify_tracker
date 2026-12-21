"""Compare durable decisions with labels defined independently of the matcher."""

from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
from uuid import UUID

from .schema import Case, Outcome


def reference_ids(case: Case):
    """Look up labels by explicit disc and track, never by normalized song text."""
    tracks = {}
    for medium in case.reference["medium-list"]:
        for track in medium["track-list"]:
            position = int(medium["position"]), int(track["position"])
            if position in tracks:
                raise ValueError(f"{case.name}: duplicate reference position {position}")
            tracks[position] = str(UUID(track["recording"]["id"]))
    return tracks


def validate(cases):
    names = set()
    for case in cases:
        if not case.name or case.name in names or not case.plays or not case.rationale:
            raise ValueError(f"Duplicate or incomplete scenario: {case.name}")
        names.add(case.name)
        ids = reference_ids(case)
        offsets = [play.seconds for play in case.plays]
        if offsets != sorted(set(offsets)) or offsets[0] < 0:
            raise ValueError(f"{case.name}: play times must increase")
        if list(case.listens) != sorted(set(case.listens)) or not set(case.listens) <= set(offsets):
            raise ValueError(f"{case.name}: invalid listen crossing")
        for play in case.plays:
            if play.provider not in {"spotify", "lastfm"}:
                raise ValueError(f"{case.name}: unsupported provider {play.provider}")
            if play.expected is not None and play.expected not in ids:
                raise ValueError(f"{case.name}: unknown expected position {play.expected}")


def score(case: Case, outcome: Outcome) -> dict:
    """A wrong release or recording is wrong even when the slot number agrees."""
    ids = reference_ids(case)
    group = case.group["id"]
    reference = case.reference["id"]
    events = []
    for play, actual in zip(case.plays, outcome.events, strict=True):
        expected = play.expected
        observed = actual.get("matched_position")
        if observed is None:
            result = "missed" if expected else "withheld"
        elif not expected or (
            tuple(observed) != expected
            or actual.get("group_mbid") != group
            or actual.get("reference_release_mbid") != reference
            or actual.get("reference_recording_mbid") != ids[expected]
        ):
            result = "wrong"
        else:
            result = "correct"
        events.append({
            "seconds": play.seconds, "title": play.title, "provider": play.provider,
            "expected_position": list(expected) if expected else None,
            "expected_recording": ids.get(expected),
            "result": result, "reason": actual.get("reason"),
            "position": list(observed) if observed else None,
            "recording": actual.get("reference_recording_mbid"),
            "group": actual.get("group_mbid"), "reference": actual.get("reference_release_mbid"),
        })
    expected = Counter((group, when) for when in case.listens)
    actual = Counter(outcome.listens)
    providers = {play.provider for play in case.plays}
    return {
        "name": case.name, "category": case.category, "rationale": case.rationale,
        "provider": next(iter(providers)) if len(providers) == 1 else "mixed",
        "policy": case.policy, "group": group, "reference": reference,
        "fingerprint": sha256(json.dumps(asdict(case), sort_keys=True).encode()).hexdigest(),
        "events": events, "expected_listens": list(case.listens),
        "listens": [list(pair) for pair in sorted(actual.elements())],
        "true_positive": sum((expected & actual).values()),
        "false_positive": sum((actual - expected).values()),
        "false_negative": sum((expected - actual).values()),
        "requests": outcome.requests, "elapsed_ms": round(outcome.elapsed_ms, 2),
    }


def totals(results):
    counts = Counter()
    for case in results:
        counts["groups_identified"] += sum(
            e["group"] == case["group"] for e in case["events"] if e["expected_position"]
        )
        counts["expected_credits"] += sum(bool(e["expected_position"]) for e in case["events"])
        counts.update(e["result"] for e in case["events"])
        for key in ("true_positive", "false_positive", "false_negative"):
            counts[key] += case[key]
        counts["requests"] += sum(case["requests"].values())
    return {k: counts[k] for k in ("correct", "wrong", "missed", "withheld",
                                   "true_positive", "false_positive", "false_negative", "requests",
                                   "groups_identified", "expected_credits")}
