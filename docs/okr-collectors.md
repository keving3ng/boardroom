# OKR collectors

Boardroom runs the platform OKR collectors itself, on a schedule, in place of the snapshot scripts that ran on the Mac and posted into Workbench. Each job writes one value per metric per UTC day into `metric_values` and re-states the recent window on every run, so late data and partial days settle on their own.

## Jobs and series

| Job | Source | Series (metric) | OKR | Window |
| --- | --- | --- | --- | --- |
| `github_actions` | GitHub Actions runs, jobs and check-run annotations | `runner_pickup_seconds_p50`, `runner_pickup_seconds_p90` | Runner job pickup time | 7 days |
| | | `runner_queue_seconds_at_peak_p90` | Runner queue time at peak | 7 days |
| | | `runner_success_pct` | Runner job success rate (runner-caused failures only) | 7 days |
| | | `runner_minutes_share_pct` | Share of Actions minutes on the self-hosted runner label | 7 days |
| | | `ci_minutes_per_pr_median`, `ci_minutes_per_pr_p90` | CI time per PR, push to green | 7 days |
| `workbench_feed` | Synced Workbench records (`tasks`, `task_events`, `auth_daily`) | `agent_clean_completion_pct` | Agent task completion rate (no retry, no manual fix) | 30 days |
| | | `auth_coverage_pct` | Share of authenticated Workbench API requests | 30 days |
| | | `test_policy_blocked_runs`, `test_policy_blocked_runs_7d` | Agent runs blocked by test policy, daily and seven-day sum (BENCH-229) | 30 days |
| | | `test_policy_block_coverage_pct` | Share of blocked agent runs Boardroom could classify | 30 days |
| `restarts` | `POST /restarts` and the controller log | `recovery_seconds_mean` | Time to recover after a runner or controller restart | 30 days |

Each value carries a `detail` object with the counts behind it and the rule text. The rules are in `boardroom/okr_rules.py`; the ones Workbench already computed keep the rules and results they had there (the tests in `tests/test_okr_rules.py` are ported from Workbench's). Cost per merged PR is not collected (deferred).

To show a series on an OKR, create the OKR with `"metric": "<series>"`; every run then also writes the day's value into that OKR's `okr_values` (recorded by `collector:<job>`). Days with nothing to measure are kept in `metric_values` with a null value and are not copied to the OKR.

A null day removes the collector's earlier OKR value only when the run can show the day was restated, never merely because it can no longer see the data. Values posted by a person are never removed.

| Series | The earlier value is removed when |
| --- | --- |
| `agent_clean_completion_pct` | every task and claim behind it is still synced and none counts for that day now (for example the task was reopened) |
| `ci_minutes_per_pr_*` | every stored run of the PRs behind it is still stored and no PR goes green that day now (for example another run on the commit failed the same day) |
| `auth_coverage_pct` | the day's counter is synced and counts no requests |
| `test_policy_blocked_runs`, `_7d` | a day it covers now has blocks but none classified |

Every other series keeps the value. The inputs are stored as `sources` in the value's `detail`, so a value collected before this was added is kept unless a later run collects it again first.

### Whole lists only

GitHub lists at most 1,000 runs per search, however many match. When the 7 days hold more, `boardroom/github.py` halves the time range until each part fits, so every run is counted. A run or job list that is still shorter than its `total_count`, or longer than the page cap, fails the `github_actions` run: the error is on its heartbeat, no value is stored, and earlier values stay.

### CI time per PR

GitHub is asked only for the last 7 days of runs, so this series is computed from stored runs instead (`ci_pr_runs`, `boardroom/ci_runs.py`). The store only gains history, so a day restated later never sees less than it did before, and each PR counts once, on the UTC day it first went green.

- A run's PR is the newest PR of its branch created no later than the run, from the pulls API. The run's own `pull_requests` is only a fallback, used the first time the run is seen: GitHub lists the PRs open now, so it empties on merge and names the wrong PR once a branch is reused. A stored number is never replaced.
- The lookup needs the token to have read access to pull requests. Without it the job still works. A run with no number then joins the PR of the same commit, else that of the previous run on its branch, else (after 7 days without a run) a new PR. In that mode a branch reused within 7 days can count two PRs as one.
- A run stored as green stays as it was, and a run created on a later day than the one a commit went green on does not change that commit.
- Days collected after they ended, before the store existed, keep the value they had.

## Heartbeats and alerts

- Each job has a heartbeat row in `collector_jobs` (last start, last finish, last success, status, error, rows) and one row per run in `collector_runs`.
- A job runs when its interval has passed since its last start, so a restart of Boardroom does not reset the schedule.
- A watchdog thread checks every minute. A job with no successful run for two intervals plus five minutes (counted from registration if it never succeeded, so missed runs across a Boardroom outage are caught on start) gets one open `missed_run` alert. The alert is printed to stderr, posted to the alert webhook if one is configured, and resolved by the job's next successful run.
- This holds for every kind of alert: it gets `notified_at` only after its post succeeds. A failed post is logged as an error, and each later check posts the open alert again (with its stderr line) until one succeeds, also after a restart. An alert resolved before any post succeeded is not sent; it stays in `GET /alerts` with `notified_at` null. With no webhook configured, the stderr line counts as sent.
- A job that is no longer configured is left out of the missed-run check, and its open missed-run alerts are resolved at start. Its heartbeat row, runs and values stay.
- `GET /collectors/status` shows each job's heartbeat, whether it is overdue, its series and the latest day per series, plus open alerts. `GET /alerts` (`?open=1` for open ones) lists alerts.

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `BOARDROOM_COLLECT_INTERVAL` | Seconds between runs of each job. | `3600` |
| `GITHUB_TOKEN_FILE` | File holding the read-only GitHub token (Actions, checks and pull requests; from the vault, `kv/services/boardroom/<name>`). The `github_actions` job is off when unset. Never logged. | unset |
| `BOARDROOM_GITHUB_REPOS` | Comma-separated `owner/repo` list the runners serve. Required with the token. | unset |
| `BOARDROOM_RUNNER_LABEL` | The self-hosted runner label to measure. Required with the token. | unset |
| `BOARDROOM_MAX_RUNNERS` | Runner slots; peak means all of them are busy while a job waits. | `16` |
| `BOARDROOM_HUMAN_ACTOR` | Workbench actor name of the human, for the completion rule. Completion is skipped when unset. | unset |
| `BOARDROOM_CONTROLLER_LOG` | Path of the controller's JSON-lines log, read on every `restarts` run. | unset |
| `BOARDROOM_ALERT_WEBHOOK_FILE` | File holding a webhook URL that receives alerts as JSON (`text`, `job`, `kind`, `message`). | unset |

`workbench_feed` runs only when Workbench sync is on (`WORKBENCH_URL`, see [workbench-sync.md](workbench-sync.md)). The `restarts` job always runs.

## Inputs Boardroom assumes

The design doc for this work lives in Workbench and was not available here, so these input formats are assumptions; adjust the readers if the real sources differ.

- Workbench feed: a sync resource `auth_daily` with one item per UTC day, `{"id": "2026-12-18", "updated_at": ..., "day": "2026-12-18", "authenticated": 30, "unauthenticated": 10}`. `tasks` items carry `status` and `completed_at`; `task_events` items carry `task_id`, `kind`, `actor`, `created_at` and `body` (the test-policy series read `body`; see [test-policy-blocks.md](test-policy-blocks.md)). Times may be ISO-8601 or Unix seconds.
- Controller log: one JSON object per line, `{"ts": <ISO-8601 or Unix seconds>, "service": "runner-3", "event": "restart" | "ready", "detail": "host boot"}`. A `restart` opens a restart for its service and the next `ready` for the same service closes it. Other lines are ignored.
- `POST /restarts` (needs `boardroom_write`) with `service`, `started_at`, `start_event`, and optionally `ready_at` and `end_event`. Posting the same `service` and `started_at` again with `ready_at` completes it.
