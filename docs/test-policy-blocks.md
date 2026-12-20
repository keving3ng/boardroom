# Agent runs blocked by test policy

This carries Workbench's BENCH-229 metric (I-M3, "agent runs blocked by test restrictions", Workbench's `GET /api/okr/test-restrictions`) into Boardroom's collectors and `/okr` page. The `workbench_feed` job computes it from synced `task_events` (and `tasks`), so it needs no new Workbench endpoint.

## Series

| Metric | What it shows |
| --- | --- |
| `test_policy_blocked_runs` | Daily count of unique agent runs blocked by a test budget or test policy. |
| `test_policy_blocked_runs_7d` | Sum of that count over the seven UTC days ending each day: the trend. |
| `test_policy_block_coverage_pct` | Measurement coverage: share of blocked agent runs that day that Boardroom could classify. |

No targets are set. Linking an OKR to one of these series with `POST /okrs` and a `metric` is up to Kevin.

## Rule

- **Block**: an `agent_block_classified` event, which Workbench writes when the agent holding a task's claim moves it to blocked. Its body is Workbench's category (`test_policy` or `other`). Human blocks are never counted.
- **Run**: one agent's claim of a task, from its `claim` to the next fresh `claim` of that task. A `claim_resumed` stays in the same run, so a run that blocks, resumes and blocks again counts once (retries within a run are deduplicated).
- **Re-check of the reason**: when Boardroom can read the blocker reason (the `updated` event of the same write, the next `claim_resumed` from blocked, or the task's current blocker), it runs Workbench's classifier on it (`TEST_RESTRICTION`, copied unchanged) after two exclusions: outages (service down, timeouts, 5xx, rate limits, lost runners) and failing product assertions never count, even if the wording also names a test budget. Without a readable reason, Workbench's own category is used.
- **Day**: a run counts on the UTC day of its first test-policy block.

## Unknown, not zero

A day's value is unknown (empty, never 0) when:

- it is before 2026-12-19, when Workbench started classifying blocks;
- no successful Workbench sync started after the day began (Boardroom has not seen that day's events); or
- agents blocked tasks that day but none of the blocks was classified.

A covered day with no blocks is 0. Today is marked `partial_day` until a sync after midnight UTC. The seven-day value is unknown until all seven days are known; its detail keeps `known_days` and the partial `known_sum`.

## Parity with BENCH-229

Workbench counts one per test-policy block event over seven days (`blocked`, of `observed` classified agent blocks). Each seven-day point carries those numbers as `bench_229_blocked` and `bench_229_observed`, worked out from the same events, plus how Boardroom's count differs: `retries_deduplicated`, `reclassified_out` (outages and product assertions Workbench called test policy) and `reclassified_in`. `parity_ok` is true when `bench_229_blocked = test_policy + retries_deduplicated + reclassified_out - reclassified_in`. A run whose blocks straddle midnight can move a count to a neighbouring day. The test `PolicyBlockTest.test_parity_with_bench_229_event_counts` replays a Workbench-style scenario and checks this.

## Coverage

`test_policy_block_coverage_pct` is the classified share of that day's blocked agent runs. An agent `updated` event that sets status to blocked with no `agent_block_classified` event within five seconds is an unclassified block. Each daily point's detail also gives `reason_known` (runs whose reason Boardroom could read) and `evidence` (`ok` or why the day is unknown).

## Pictures

| | Desktop | Phone |
| --- | --- | --- |
| Before | ![Before, desktop](test-policy-blocks/before-desktop.png) | ![Before, phone](test-policy-blocks/before-phone.png) |
| After, with demo data | ![After, desktop](test-policy-blocks/after-desktop.png) | ![After, phone](test-policy-blocks/after-phone.png) |

The "after" pictures use made-up demo events through 2026-12-30, not real measurements.

## Assumptions

- Synced `task_events` items carry Workbench's event `body`, as the events table does. Without it, every block has an unknown category and the days come out unknown, not zero.
- Workbench's history before 2026-12-19 has no classified blocks, so it is not back-filled.
