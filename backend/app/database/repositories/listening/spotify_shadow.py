"""Profile-scoped poll evidence and existing publication links for diagnostics."""

import json


def poll_rows(db, user_id):
    """Read one consistent timeline including unresolved and removed evidence."""
    # Avoid walking a profile’s entire ZIP history via the owner/time index.
    rows = db.execute("""
        SELECT e.id, e.listened_at_us, e.original_report_json,
               e.excluded_from_completion, e.resolution_status,
               json_extract(e.resolution_json, '$.reason'), l.id
        FROM ingestion_sources s
        JOIN song_events e INDEXED BY ix_events_source ON e.ingestion_source_id=s.id AND e.user_id=s.user_id
        LEFT JOIN attempt_events ae ON ae.user_id=e.user_id AND ae.event_id=e.id
        LEFT JOIN album_listens l ON l.attempt_id=ae.attempt_id AND l.user_id=e.user_id
                                  AND l.source='automatic'
        WHERE s.user_id=? AND s.provider='spotify' AND s.kind='connection' AND s.transport='poll'
        ORDER BY e.listened_at_us, e.replay_key, e.id
    """, (user_id,))
    for event_id, time, raw, excluded, status, reason, listen in rows:
        yield dict(event_id=event_id, time_us=time, report=json.loads(raw),
                   excluded=bool(excluded), status=status, reason=reason,
                   listen=listen)
