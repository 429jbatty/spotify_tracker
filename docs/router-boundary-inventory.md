# Workflow redesign inventory

Redesign one complete workflow at a time, covering its entry points, services,
persistence, recovery, and user-facing behavior as applicable. Build clean
replacement modules when useful, cut over each workflow, and retire its old
execution path. Extract shared capabilities when their callers' needs are clear.

The root-cause inventory below tracks outcomes across workflows. Set `Fixed` to
`true` only when all listed observable issues are addressed and validated.

| Order | Workflow slice | Scope | Fixed |
| --- | --- | --- | --- |
| 1 | [Spotify tracking](spotify-tracking-redesign.md) | Redesign the shared API and scheduled tracking write path to preserve concurrent library changes and guard overlapping syncs. | true |
| 2 | Import review resolution | Make each review decision atomic and handle retries and stale decisions explicitly. | false |
| 3 | Automatic imports and recovery | Make candidate writes and provenance atomic, preserve intentional checkpoints, and repair restart and failure handling for both sources. | false |
| 4 | Metadata refresh and maintenance | Preserve concurrent edits and isolate failed items in continuing batches. | false |
| 5 | Deletion and provenance | Define and enforce ownership of imported listens and memberships, including album and profile cleanup. | false |

| Priority | Root cause | Observable issues | Fixed |
| --- | --- | --- | --- |
| P1 | Workflow and persistence boundaries do not match | Review collection, feedback, and event changes now commit atomically as part of the authorization work. The broader review slice still tracks retries and stale decisions. | true |
| P1 | Authorization is detached from the eventual write | Spotify ZIP upload now rechecks the original profile UUID and owner under the queue write lock and removes unclaimed artifacts on conflict. | true |
| P2 | Background jobs lack an explicit execution owner and recovery protocol | Import jobs can be dispatched twice, have unbounded worker threads, and remain queued or running after database failures. | false |
| P2 | Long-running and blocking work lacks a consistent execution boundary | ZIP upload still writes file chunks synchronously on the event loop. Hashing and queue writes run in a worker thread. | false |
| P2 | Equivalent API operations are implemented independently | Legacy and user-scoped album edits return different duplicate-conflict shapes, preventing the frontend merge flow. | false |
| P2 | Data invariants are not enforced at the write boundary | Invalid listen timestamps can be persisted, and path-unsafe profile slugs can create profiles that cannot be reached through their routes. | false |
| Cleanup | Application outcomes are coupled to HTTP details | Authentication services raise or return HTTP exceptions, and duplicate album conflicts are identified by parsing error strings. | false |

The workflow slices above start with persistence; other root causes remain
tracked below and should be addressed as the relevant workflows are redesigned.
Import runner and execution boundaries overlap and should be designed together.

Spotify tracking validation covered the backend suite, review regressions, and
an isolated SQLite backup integrity check. The production cutover procedure
includes stopping and starting the systemd units on the deployment host.
