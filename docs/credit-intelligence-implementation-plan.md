# Connections design and implementation plan

**Implemented design.** Connections answers three questions about the music in a profile's library. Each answer comes from stored album credits. Reads require neither a provider call nor a database write. Listening frequency plays no part in the results.

| Question | What the listener gets | API under `/api/users/{user_slug}/connections` |
| --- | --- | --- |
| Who worked across my albums? | Recurring contributors, search by name or role, and a person's credits on individual albums. | `/recurring`, `/contributors`, `/people/{person_key}` |
| What can I explore from here? | A graph of albums and people with credited roles on the edges, optionally focused on an album or person. | `/graph` |
| How are these two albums connected? | Shared contributors, or a short chain through other library albums, with explanations and up to three alternatives. | `/album-connection` |

The current UI uses all five routes. It uses credit-coverage and search-limit reasons to explain sparse or incomplete results. Numeric coverage and search diagnostics are also part of the public response. A sixth route, `/album-pairs`, has tests and no known in-repository production caller. Keep it working through the redesign and decide its future separately.

## Responsibilities

The [application architecture](architecture-boundaries.md#feature-package-convention) applies here. Each public operation gets the data it needs, applies its feature rules and returns the existing API shape.

| Module in `services/connections/` | Owner |
| --- | --- |
| `entrypoints.py` | Resolve the profile, coordinate its scoped reads, and call the operation selected by the router. |
| `contributors.py` | Recurrence, ranking, search, pagination and person detail. |
| `graph.py` | Select the visible neighborhood and build its album nodes, contributor nodes and evidence edges. Also build the graph for a returned path. |
| `paths.py` | Identify shared people or find bounded indirect paths. Rank and explain the paths found. |
| `credits.py` | Group facts by album and person and apply the credit eligibility and evidence rules shared by those operations. |
| `models.py` | Keep types shared by multiple operations, such as contributor and album summaries. Keep single-operation helpers beside their callers. |

Keep album-pair logic isolated in its existing module. Build response fields alongside the operation that knows what they mean. Share album or edge formatting when two operations actually need the same representation. The existing Pydantic schemas define the wire format.

## SQLite reads and scope

Shared credits live in `album_credit_facts`. Membership in `user_albums` defines the profile's library. The routes are public profile reads under the [authorization policy](authorization-route-inventory.md). Both selected albums, every intermediate album, and all contributor evidence must come through that profile's membership join.

Put the read SQL in a concrete `ConnectionRepository(session, profile_id)`. Move the current Connections reads out of `CreditRepository`, which continues to stage projected facts in the album writer's transaction. Start a read snapshot with `begin_read` before resolving the slug. Finish all related queries in the same snapshot, then release it before expensive graph traversal. The router passes the application's session factory. Materialize scalar rows and close the session before returning them to the operation. A database error propagates as an operational failure.

Use one read transaction per operation and capture the scalar profile ID and slug before ending it; do not use an expired or detached ORM profile afterward. Ensure the read transaction ends on both success and failure without committing changes.

The reader needs three operations:

- **Album details by ID.** Return the selected library albums, including those with zero credit facts. The membership check and the display lookup are the same query.
- **Credit rows.** Use one scoped query over membership, albums and facts. Select only album display fields, person identity, role, evidence flags, ingestion version and track count used by the API. Give this query an exact person-key filter for detail and an album-ID filter for direct comparisons. Its unrestricted form serves discovery, graph and indirect search. Use named scalar columns so helpers can consume the rows after the transaction. The same query can support the album-pair compatibility route.
- **Coverage.** Count library memberships, distinct albums with facts and total facts before filtering. Use SQL aggregates for routes that return coverage. An empty library has a zero coverage ratio. Contributor search and detail can skip these counts.

This uses the current tables and indexes. Detail reads only one person's facts. Direct comparisons load only the two albums' facts, plus the inexpensive-to-transfer aggregate coverage result. Discovery needs all recurring candidates before ranking or pagination, so begin with one scoped library read. Keep sorting and selection in one place. If reading repeated display data or computing discovery results becomes expensive on a representative library, use its query plan and row counts to choose the next improvement.

## Selection rules

Use the stored `person_key` for identity. Count distinct primary artists by artist MBID when available, otherwise by normalized name. Group supporting evidence by the particular person and album. Retain raw roles, role buckets, quality flags, identity resolution and ingestion versions. Prefer local artwork when available.

- **Discovery.** Exclude the primary-artist role, facts flagged as primary-artist candidates, unresolved identities, generic instruments and the existing normalized non-person labels. Keep single-track and low-track-share credits. A recurring contributor has credits on at least two albums by two primary artists. Rank by distinct albums, then distinct artists, then display name and person key. Search the eligible pool by normalized name or role, require every query token, and paginate after matching. Person detail includes the wider evidence recorded for that person and orders albums by artist, title and ID.
- **Graph.** Start with recurring contributors who have eligible production, writing/composition, mixing/mastering, engineering or performer credits. Prioritize contributors matching the focus, then fill from the ranked list. A focused album qualifies when it has an eligible edge to a recurring contributor; reserve its slot before applying per-contributor and total album caps. Pick the strongest eligible album links by evidence count, with artist, title and ID as tie-breakers. Emit each person and album once, and each displayed person/album edge once. Keep the existing cap defaults and maxima in the router. An unavailable focus falls back to the default view.
- **Evidence.** For a representative role, use the most frequent eligible role on the relationship. Break ties in the role order listed above. Detail may expose credits that discovery filters. A person can connect two albums through different eligible roles.

Preserve the evidence exposed by each existing response when consolidating rules: discovery, direct connections and graph summaries can include non-noise roles outside the graph set, while indirect topology currently aggregates graph-eligible roles. Test counts and flags for both views; do not silently discard evidence to force a single representation. When a person has different roles on the two albums, describe each relationship using its own role while preserving the response schema.

## Connect two albums

1. Reject the same album twice with the existing 400 response. Return 404 for an unknown profile, a missing selected library album or a missing scoped person in the detail operation. An album outside the profile and an unknown album have the same result.
2. Read both albums' credits. Intersect the eligible people on each. When there is a direct match, return all shared contributors and up to four one-hop paths. Keep the direct ranking by eligible credit count across both albums, role priority on the first, name and person key. If either album has no eligible links, return a completed empty result. Both cases avoid loading the library's credit rows.
3. Only a pair with eligible links on both ends and no direct match needs the wider graph. The coverage result gives the **exact fact count in the same snapshot**. Check the indirect-search deadline before issuing the bulk read. A hard fact ceiling would reject even a simple path if unrelated facts put the library above it; do not ship one without representative measurements and a deliberate decision on its user impact. Evaluate memory and latency first, including a known four-hop path in a large library. If a measured ceiling is needed, report incomplete input as limited rather than no path. Reuse the scoped query and build adjacency once, indexed by album and person.
4. Reuse the bounded breadth-first search. Advance one person and one album per hop, prevent cycles within a path, and use deterministic neighbor ordering by role, evidence and stable identity. Stop after finding four distinct paths or exhausting a budget. Sort the paths found by hop count, identity confidence, supporting credit count, role priority and stable names/IDs. The best result means the highest-ranked path found within these limits. Searching the rest of a dense layer for a stronger alternative would be a separate ranking decision.
5. Retain the four-hop ceiling, five-second deadline, 10,000 expanded states, 50,000 candidate edges, 20,000 queued states and 250 albums per contributor. Check elapsed time before the bulk query, during graph construction and during traversal. The deadline is cooperative, so measure total request latency including SQLite. Preserve limit reasons and counters. A truncated search may return paths it found and must report `no_path=false`. Use `no_path=true` only for a completed negative result within the four-hop scope. A valid pair without credits still gets its two album nodes.

If a future input ceiling maps to `expansion_limit`, update the UI wording to describe a size or work limit without claiming the library is highly connected; the limit may be hit before traversal.

Return `shared_contributors`, `no_direct_connection`, `best_path`, `alternate_paths`, evidence and statuses under their existing schemas. Render the best path with its intermediate albums and people. Keep node IDs stable so the client can follow the explanation on the graph.

## Implementation and acceptance criteria

1. **Data access and direct comparisons.** Establish a baseline on the existing API fixture and a representative larger, disposable library. Implement the scoped reader and shared evidence rules. Move person detail and direct comparisons first. Test cross-profile evidence, a bridge album available only to another profile, zero-fact membership, and membership/fact changes during a multi-query read. Verify detail and direct/isolated pairs avoid loading unrelated fact rows.
2. **Discovery and graph.** Move selection and formatting to the modules above. Preserve pagination, ranking, role evidence, sparse-coverage messages, and deterministic ordering under shuffled input. Test a focused album that would otherwise fall outside the display cap. Move the compatibility route to the same scoped reader and remove superseded code once its callers have moved.
3. **Indirect search.** Reuse the existing traversal with the new input. Test a four-hop explanation, alternative paths, a hub, cycles, and completed versus limited negatives. A cutoff test must use albums with eligible links at both ends and no direct connection so it exercises traversal; separately verify an isolated pair completes even with a zero search budget. If a load ceiling is adopted, test the exact limit and one fact above it. Verify the graph and each hop contain only library-scoped evidence.
4. **Client and measurement.** A focus change should fetch the graph without refetching recurring contributors. Display a pair-search result even when the recurring list is empty. Scope completed pair responses and search state to the selected profile and abort or reset them on profile changes; test switching profiles after a completed result, including to a sparse profile. Exercise these interactions and limited/no-path messages in frontend tests. On the same larger fixture, compare elapsed time, query count and rows loaded for detail, initial discovery, a direct pair and a difficult indirect pair. Check peak memory and whether any proposed input ceiling would exclude ordinary libraries. Use measured costs to justify any further index, query split or search change. The compatibility album-pairs route has its own potentially large pair enumeration and is not bounded by the indirect-search controls.

Run the focused Connections API and credit-projection tests, then `make test`. For client changes, run the frontend tests, lint and build, and check focus and pair results in the browser. The implementation is ready to ship when the public contracts hold, data stays scoped, direct/detail reads are narrow, and dense searches report their limits honestly.

## Decisions and status

Retain the current eligibility thresholds, direct-first policy and role ordering as the implementation baseline. Changes to the meaning of “best,” showing indirect alternatives alongside a direct match, and retiring suggested pairs require a product decision. The implementation uses the existing traversal budgets. A hard input ceiling requires an explicit release decision and measurements on libraries larger than the test fixture below.

## Validation and measured costs

The focused API suite checks profile scope, including a bridge that exists only
in another library and a concurrent credit and membership change. It also checks
that the direct and detail routes only materialize relevant rows, that focused
albums stay visible within both graph caps, and that different roles appear in
the explanation. Search coverage includes four-hop, disjoint, zero-fact, time,
state and hub expansion cases. Frontend tests cover graph-only focus refreshes
and profile switches after a pair result.

The full backend suite ran 446 tests with one skip. All 104 frontend tests
passed, and lint and build completed. In the browser, the bundled frontend
against a seeded SQLite API passed contributor and album focus, direct and
indirect paths, the result limit, and a completed no-path result. A 390-pixel
viewport displayed a sparse profile's direct pair without horizontal overflow.
The browser run used public profile access.

On a disposable SQLite library with 2,000 albums and 29,933 facts, the median of
five warm local HTTP requests improved as shown below. The comparison starts
from the earlier package split, before the scoped read and workflow changes.
Query counts cover SELECT statements. Credit row counts exclude album details
and aggregates.

| Request | Median before → after | SELECTs before → after | Credit rows before → after |
| --- | ---: | ---: | ---: |
| Contributor detail | 541.9 → 1.5 ms | 2 → 2 | 29,933 → 2 |
| Initial graph | 762.0 → 413.3 ms | 5 → 4 | 29,933 → 29,933 |
| Direct pair | 535.1 → 5.0 ms | 6 → 5 | 29,933 → 3 |
| Four-hop pair | 820.7 → 437.8 ms | 6 → 6 | 29,933 → 29,935 |
| Disjoint pair | 797.3 → 427.7 ms | 6 → 6 | 29,933 → 29,949 |

The four-hop path completed before and after. Peak Python allocations during
that request fell from 87.8 to 31.5 MiB in separate measured runs. SQLite's
query plan uses the existing credit indexes for person and album predicates.
The full scan for indirect search is still a synchronous read and may dominate
request cost at larger library sizes. These timings are fixture results rather
than a production latency commitment.

To validate independently, run the targeted API tests in
`tests.test_api_credit_intelligence` and open a seeded profile's Connections
page. Explore an album, compare a pair with known shared credits, then compare
a pair with no path. A sparse profile with two same-artist albums and shared
credits should still display its direct result.
