# Spotify tracking implementation prompt

The prompt below records the handoff from the PR 59 baseline. The linked plan
owns the design and acceptance criteria.

```text
Implement docs/spotify-tracking-structure-proposal.md, following the workflow
redesign principles in docs/services-structure-review.md.

Read AGENTS.md. Verify the current branch against the plan's baseline, account
for subsequent changes, then implement the complete tracking slice. The plan
contains the agreed boundaries, removals, behavior changes, exclusions, and
acceptance criteria. Resolve local implementation choices autonomously;
identify material discrepancies instead of restarting architecture discovery.

Existing tests are evidence, not an immutable specification. Rewrite or delete
tests that protect obsolete behavior or implementation structure. Preserve the
plan's explicit product and data-integrity requirements, cover the supported
replacement, and leave the resulting suite passing. Do not keep production
code or compatibility solely to satisfy an old test.

Finish implementation and validation. Keep obsolete-state migration separately
reviewable from structural extraction. Preserve unrelated work and do not
upgrade existing development/production databases, deploy, merge, or push.
Obtain one independent review against the simplification criteria and address
concrete findings without an open-ended redesign loop.

Report the final call path, mechanisms eliminated separately from code moved,
new mechanisms and their purpose, intentional behavior/test changes, necessary
compatibility, validation results, and any unmet acceptance criteria. Passing
tests and moving files alone do not establish completion.
```
