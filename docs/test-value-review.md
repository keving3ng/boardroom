# Test-value review (BOARDROOM-8)

This is the Bullpen test-budget pilot (BULLPEN-269, `docs/test-budget-pilot.md` in the bullpen repo) adapted to Boardroom. It uses the shared test-value rules (AGENTCONFIG-53, `docs/test-value-rules.md` in kegclaude) and does not restate them. Scope: the OKR calculation (`boardroom/okr_rules.py`, `boardroom/collectors.py`) and the Workbench sync contract (`boardroom/sync.py`, `boardroom/workbench.py`), including replay. Here replay means the same or older data reaching Boardroom again: a page fetched again, a collector run again, an outbox event sent again, or synced events read back in a different order.

Reviewed on `main` at `a14c2bc`. The source doc the ticket cites (DOC-D66AC4222F91) is in Workbench and was not read. This review follows the pilot note and the shared rules instead.

## Current defaults: no cap to move or retire

- Boardroom has no test budget, ceiling or size check: no file, line, test-count or runtime cap in `tests/`, `scripts/` or `.github/`. So the pilot's temporary 10% transition has nothing to apply to, and nothing needs retiring. No new cap is added.
- Test runner: the standard library's `python3 -m unittest discover -s tests`, with no per-test timeout and no dependencies.
- CI (`.github/workflows/ci.yml`) runs only `scripts/check_public.py`, not the unit tests. The local suite is the check. This review does not add a CI test job or any new suite.

## How coverage was checked

For each replay or contract guard, the guard was removed in a scratch copy of the repo and the suite was run against it. A guard is covered if some named test fails without it. If no test fails, the guard is uncovered.

| Guard | Code | Removed, what fails | Outcome |
| --- | --- | --- | --- |
| A resent `ask_resolved` is not posted twice | `flush_outbox`, `WHERE sent_at IS NULL` | `AskResolvedTest.test_resolved_ask_is_posted_once` (only this test) | Cited, unique: keep |
| Retries within one run count once | `blocked_runs`, `open_runs.get(actor)` | 3 tests in `PolicyBlockTest` | Cited |
| Events read newest first are sorted back into time order | `_ordered`, `timeline.sort(...)` | none | **New test** |
| The same agent claiming again starts a new run | `blocked_runs`, `open_runs.pop(actor)` on `claim` | none | **New test** |
| A replayed page with nothing past the cursor stops the pull | `pull_resource`, `newest <= cursor` | none | **New test** |
| An older version never overwrites a newer stored one | `pull_resource`, `WHERE excluded.updated_at >= ...` | none | **New test** |

Coverage cited without a new test (justified no-additions). Each one was read; the row names the test that fails if the behaviour breaks:

- Collector rerun replaces that day's value: `RunJobTest.test_a_rerun_replaces_the_value_for_the_same_day`.
- Records sharing one `updated_at` across pages are not skipped (keyset with id tiebreak): `PullTest.test_records_sharing_an_updated_at_across_pages_are_not_skipped`.
- A bad page stores nothing and keeps the cursor, so the next run fetches it again: `PullTest.test_bad_page_stores_nothing_and_keeps_the_cursor`.
- A failed `ask_resolved` post is kept and retried: `AskResolvedTest.test_failed_post_is_retried_on_the_next_run`.
- Telegram updates are consumed once and a second press changes nothing: `AskThroughTelegramTest.test_second_press_does_not_change_the_decision_and_updates_are_consumed_once`.
- Parity with Workbench's BENCH-229 counts on a replayed scenario: `PolicyBlockTest.test_parity_with_bench_229_event_counts`.
- Days with no sync evidence stay unknown: `PolicyBlockTest.test_missing_evidence_stays_unknown` and `SourceJobsTest.test_the_feed_job_counts_test_policy_blocks_only_on_days_a_sync_covers`.

## New tests: the failure each catches, and red/green

Each test was run against the parent code with only its guard removed (red), then against the current tree (green). The red output shows the test's own assertion failing, not an import or setup error.

1. `ReplayTest.test_a_replayed_page_with_nothing_past_the_cursor_stores_nothing_and_stops` (`tests/test_sync.py`). Failure: a Workbench that ignores the cursor makes one pull request 500 pages and report 1,000 records stored when 2 records exist. Red: `AssertionError: 1000 != 2`.
2. `ReplayTest.test_an_older_version_replayed_after_a_newer_one_does_not_overwrite_it`. Failure: an older copy of a task, served after a Workbench restore or by a lagging copy, overwrites the newer one, so `GET /workbench/tasks` and the completion OKR read a stale status. Red: `AssertionError: 'ready' != 'done'`.
3. `PolicyBlockTest.test_events_read_newest_first_from_the_sync_store_are_put_back_in_time_order` (`tests/test_okr_rules.py`). `collectors._feed` hands over synced `task_events` newest first. Failure: without the sort, a block whose resume names an outage (HTTP 502) is counted as a test-policy block. Red: `Tuples differ: (1, 0) != (0.0, 1)`. A first version of this test only reversed the existing fixture, and it passed without the sort, so it was rewritten around the resume reason before it was kept.
4. `PolicyBlockTest.test_the_same_agent_claiming_again_after_a_block_starts_a_new_run`. Failure: an agent that claims a task fresh after a block has its second run folded into the first, so the daily count is too low (1 instead of 2) and reports a retry that never happened. Red: `Tuples differ: (1, 1) != (2.0, 0)`.

New dependencies, fixtures or suites: none. Tests 1 and 2 use a small in-memory stand-in for Workbench (`ReplayedPages`) instead of the HTTP fake, so they run in milliseconds.

## Real examples

- **Useful, kept.** `AskResolvedTest.test_resolved_ask_is_posted_once` is the only test that fails when the outbox sends already-sent events again. Without it, every sync run would post each `ask_resolved` to Workbench again. This is a unique contract guard, so rule 4 keeps it.
- **Redundant, cut.** `ScheduledSyncTest.test_status_needs_a_boardroom_token` (`tests/test_sync.py`) and `OkrPageTest.test_chart_data_needs_a_boardroom_token` (`tests/test_charts.py`) only checked that `/sync/status` and `/okr/data` return 401 with no token or an unknown one. Both routes are listed in `TokenAuthTest.GUARDED_GETS`. With the token check removed from either route, `TokenAuthTest.test_tokens_not_minted_by_boardroom_are_refused_on_every_boardroom_route` fails, and it tries more token shapes (Workbench-style, a Boardroom-shaped forgery, empty, none). The security coverage is not unique, so rule 4 allows the cut. The sync one also started its own server and sync thread.

Kept even though it looks like overlap: `TokenAuthTest.test_health_routes_need_no_token`. `HealthRoutesTest` calls the health routes with a token, so only this test catches a health route that starts asking for one.

## Runtime and flakes

Measured on this host with a small timing wrapper around `unittest` discovery (same suite, same command), three runs one after another:

- Before (`a14c2bc`): 108 tests, 36.1 s, 35.7 s, 35.9 s. All pass.
- After: 110 tests, 38.2 s, 34.4 s, 34.8 s. All pass.
- Difference: within run-to-run noise. The four new tests together take under 0.1 s. Cutting the sync auth check removes one server and sync-thread start-up.
- Slowest tests (each 1.1-1.8 s, unchanged): the token CLI subprocess test, the scheduled-sync interval test, the version-2 schema upgrade, and the Telegram and route-wide auth tests that start a server. Each has a stated reason (a real subprocess, a real file database or a real HTTP server).
- Flakes: none. The full suite passed in all six runs plus the earlier plain `unittest` runs (38.0 s, 58.2 s and 39.1 s: the host disk is slow and timings vary). The four new tests passed five repeat runs each. They use fixed timestamps, in-memory SQLite and no network, clock or thread.

## Guidance for later changes

Before adding a Boardroom test, follow the shared rules: name the observable failure, check this file's table and the existing tests for it, and record the outcome (new, cited or no-test) in the commit message. For a guard in OKR calculation or sync, the quickest coverage check is the one used here: remove the guard in a scratch copy (`git archive HEAD | tar -x -C <dir>`) and run the suite. Do not add a test-count, line or runtime cap. If one is ever needed, it follows rule 7 of the shared rules: written down with its ticket and an exit condition.
