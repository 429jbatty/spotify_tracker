"""Bound only new operation records after context merging and redaction."""
import json

MAX_RECORD_BYTES = 16 * 1024
_REQUIRED = frozenset(("event", "timestamp", "level", "logger", "observability_schema_version",
                       "operation_id", "operation_type", "trigger", "caused_by_operation_id",
                       "request_id", "validation_run_id", "outcome", "duration_ms", "detail_truncated"))


def bound_event(_logger, _method, event):
    if not str(event.get("event", "")).startswith("operation_"):
        return event
    bounded = {key: value for key, value in event.items()
               if type(value) in (str, int, float, bool, type(None)) and len(str(key)) <= 80
               and (not isinstance(value, str) or len(value) <= 160)}
    truncated = len(bounded) != len(event)
    if truncated:
        bounded["detail_truncated"] = True
    while len(json.dumps(bounded, ensure_ascii=True).encode("utf-8")) > MAX_RECORD_BYTES:
        optional = next((key for key in reversed(bounded) if key not in _REQUIRED), None)
        if optional is None:
            break
        bounded.pop(optional)
        bounded["detail_truncated"] = True
        truncated = True
    if truncated:
        bounded["detail_truncated"] = True
    return bounded
