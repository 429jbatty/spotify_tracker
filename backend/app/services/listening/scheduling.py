"""Dispatch and retry policy for the existing listening worker."""

from backend.app.database.repositories.recording_mapping_repository import DAY_US


# Busy passes yield briefly; provider failures and completed misses back off separately.
BUDGET_RETRY_US = 60_000_000
TRANSIENT_RETRY_US = tuple(minutes * 60_000_000 for minutes in (10, 30, 120, 360))
YIELD_REASONS = {"batch_budget", "reference_budget", "reference_candidates_truncated", "provider_cooldown"}
MISS_RETRY_US = (DAY_US, 7 * DAY_US, 30 * DAY_US)


def schedule_retry(event, status, explanation, now_us, *, cached_miss=False):
    """Record retry progress in the existing decision and return its next due time."""
    if status in {"conflict", "resolved"}:
        return None
    reason = explanation["reason"]
    prior = event.explanation or {}
    previous_reason = prior.get("retry_reason", prior.get("reason"))
    previous_count = 0 if prior.get("parked") else prior.get("retry_count", 0)
    if reason in YIELD_REASONS:
        if previous_count:
            explanation.update(retry_reason=previous_reason, retry_count=previous_count)
        return now_us + (TRANSIENT_RETRY_US[0] if reason == "provider_cooldown" else BUDGET_RETRY_US)

    count = previous_count if previous_reason == reason else 0
    if cached_miss and count:
        # The shared negative cache can be newer than this event's last search.
        explanation["retry_count"] = count
        return now_us + DAY_US
    explanation["retry_count"] = count + 1
    if reason == "provider_unavailable":
        return now_us + TRANSIENT_RETRY_US[min(count, len(TRANSIENT_RETRY_US) - 1)]
    if count >= len(MISS_RETRY_US):
        explanation.update(parked=True, parked_at_us=now_us)
        return None
    return now_us + MISS_RETRY_US[count]


def budget_order(inputs, budget):
    """Reserve a quarter of distinct remote calls for retries, sharing one memo.

    Fresh work runs up to its allowance, then retries get all remaining calls.
    Resume any unvisited fresh rows with whatever the retries did not spend.
    """
    fresh = (event for event in inputs if event and event.next_check_us is None)
    retries = [event for event in inputs if event and event.next_check_us is not None]
    reserve = budget.remaining // 4 if retries else 0
    budget.remaining -= reserve
    while budget.remaining and (event := next(fresh, None)) is not None:
        yield event
    budget.remaining += reserve
    yield from retries
    yield from fresh
