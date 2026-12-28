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

## Heartbeats and alerts

- Each job has a heartbeat row in `collector_jobs` (last start, last finish, last success, status, error, rows) and one row per run in `collector_runs`.
- A job runs when its interval has passed since its last start, so a restart of Boardroom does not reset the schedule.
- A watchdog thread checks every minute. A job with no successful run for two intervals plus five minutes (counted from registration if it never succeeded, so missed runs across a Boardroom outage are caught on start) gets one open `missed_run` alert. The alert is printed to stderr, posted to the alert webhook if one is configured, and resolved by the job's next successful run.
- A job that is no longer configured is left out of the missed-run check, and its open alerts are resolved at start. Its heartbeat row, runs and values stay.
- `GET /collectors/status` shows each job's heartbeat, whether it is overdue, its series and the latest day per series, plus open alerts. `GET /alerts` (`?open=1` for open ones) lists alerts.

## Configuration

| Variable | Meaning | Default |
| --- | --- | --- |
| `BOARDROOM_COLLECT_INTERVAL` | Seconds between runs of each job. | `3600` |
| `GITHUB_TOKEN_FILE` | File holding the read-only GitHub token (from the vault, `kv/services/boardroom/<name>`). The `github_actions` job is off when unset. Never logged. | unset |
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
