# Process-review OKRs

Process review #10 (approved 19 Dec 2026) asked Boardroom to track whether process fixes hold. That covers how long Bullpen's self-audit findings take to reach a verified fix and how often they come back. It also asked for baselines of six process problems. This page lists every series: where its data comes from, its window and denominator, and the inputs it still lacks.

All of them are written by the `process_review` collector job. It uses the same scheduler, heartbeat, missed-run alert and `metric_values` daily history as the other collectors (see [okr-collectors.md](okr-collectors.md)), and each series has a chart on `/okr` (see [okr-charts.md](okr-charts.md)). The job always runs. Each run re-states the last 30 UTC days and upserts one value per series per day, so running it again, or posting the same input again, changes nothing.

## Baselines before targets

`GET /process/baselines` (any Boardroom token) lists each series for the last 30 days:

- its known days, mean, median, latest value and the daily trend;
- the number of findings in each state;
- when findings were last received.

It gives a series no target until it has 14 known days. Until then the entry says how many known days it has. These aggregates are what the weekly review (BULLPEN-264) reads. They hold counts and dates only, never finding titles or task text.

No target is proposed on this page yet. Boardroom's collectors are not running live, so none of these series has a real baseline. Set targets with `POST /okrs` (with `metric`) once `/process/baselines` reports the baseline as ready.

## Self-audit findings (BULLPEN-262)

**Source.** This is Bullpen's `GET /api/audit-findings` view: per finding, its id (`AF-…`), category, state, dates, counters, the reports that observed it and evidence links. There are two ways to get it into Boardroom:

- Bullpen (or anyone with `boardroom_write`) posts the view to `POST /process/audit-findings`. A large view can be posted in batches of findings.
- When `BOARDROOM_BULLPEN_URL` is set, the job fetches `<url>/api/audit-findings` itself on each run, with an optional bearer token from `BOARDROOM_BULLPEN_TOKEN_FILE`.

If that fetch fails, or the view cannot be read, the run still computes every series from what Boardroom has stored. The run is recorded as failed, with the error in `GET /collectors/status`, so the missed-run alert fires if it keeps failing. The five finding series carry `not_refreshed` in each day's detail and in `GET /process/baselines` until a run fetches again. The `/okr` page marks all of this job's cards "Not up to date", including the series that were restated.

Finding and history states are `new`, `open`, `waiting`, `handled`, `resolved` and `reopened`. `handled` (a fix ticket is linked) is not resolved, so it counts as open. A state outside this list does not fail the batch: a finding in an unknown state is skipped whole (anything already stored for it stays as it was), and an unknown history entry is skipped alone. The POST response counts them in `skipped`. After the job's own fetch, the five finding series carry `skipped_records` in each day's detail and in `GET /process/baselines` when that count is above zero.

The findings and their reports stay in Workbench and Bullpen. Boardroom drops titles on intake and keeps ids, states, dates, report ids and evidence ids. Report rows are keyed by (finding, report, state, time) and evidence rows by (finding, report, role, kind, ref). Re-posting therefore adds nothing.

**Coverage.** A day is known from 22 Dec 2026, when BULLPEN-262 shipped, up to the last intake. Days before that are unknown, and so are days after the last intake. They are shown as gaps, not zeros. On the day of the last intake the detail says `partial_day`.

The detail also flags three gaps in the input:

- `view_limit_reached`: Bullpen's view lists at most 100 findings, so older ones may be missing.
- `history_missing`: findings without report history, timed from `firstSeen`/`resolvedAt` instead.
- `undated_evidence`: evidence whose source row is gone.

The detail carries Bullpen's own `recurrences`/`reopens` totals as a cross-check.

| Series | Rule | Window and denominator |
| --- | --- | --- |
| `audit_finding_resolution_hours_median` | Hours from the report that first saw a finding, or reopened it, to the report whose verified fix resolved it. A later report that sees an already resolved finding again with old evidence does not resolve it a second time. | Daily median by the UTC day of the resolving report. `resolved` = resolutions that day. |
| `audit_finding_recurrences` | A later report that cites evidence no earlier report of that finding cited. A daily and a weekly report with overlapping windows citing the same evidence are one occurrence (`overlapping_reports`). | Daily count by the day of the report. |
| `audit_finding_reopens` | Reports that reopened a resolved finding. | Daily count. |
| `audit_findings_open` | Findings not resolved at the end of the day, replayed from report history. | Daily count. |
| `audit_finding_recurrence_pct_30d` | Share of findings that recurred or reopened. | Trailing 30 days. Denominator: distinct findings with a report in those 30 days. |

## Baselines from DOC-C5A4CF1DE773

The review document lives in Workbench and was not available here. The rules below are Boardroom's working definitions. Change them here and in `boardroom/process_review.py` if the review meant something else.

The three series that read synced Workbench records are unknown on days after the last successful Workbench sync. The day that sync started is marked `partial_day`.

| Series | Source | Rule | Denominator |
| --- | --- | --- | --- |
| `unchanged_blocker_retries` | Synced Workbench `task_events` | A claim or resumed claim by an agent after the task was blocked, where the run it starts ends blocked again with the same reason. Reasons are compared lowercased, with numbers and ids removed. Daily, by the day of the retry. | `retries_after_block`. The detail splits these into `unchanged`, `changed`, `not_blocked_again` and `reason_unknown`. |
| `unauthorized_sensitive_actions` | **Missing input** | Sensitive actions (deploys, token mints and revocations, approvals, secret reads) taken without the approval they need. | Needs a sensitive-action log with each action's approval, from Bullpen or Keg, synced into Boardroom. Until then every day is unknown. |
| `duplicate_infra_requests` | Synced Workbench `tasks` | A task labelled `infra` is a duplicate when another `infra` task with the same normalised title was created earlier and was not done or cancelled at the time. Daily, by creation day. | `infra_requests` created that day. |
| `world_auto_recovery_pct` | `service_restarts` (`POST /restarts` and the controller log) for services named `world…` | Restarts that reached ready with no manual step: `end_event` does not mention manual, human or by hand. Daily, by restart day. | World restarts that reached ready. Restarts not ready yet are counted as `pending` and left out of the denominator. No World restart that day means unknown. |
| `usage_coverage_pct` | Synced Workbench `task_events` and `usage` | Agent runs (claim or resumed claim by an agent) whose task has a usage record on the same UTC day as the run started. | Agent runs started that day. |
| `unrelated_release_delays` | **Missing input** | Releases held back by work unrelated to them, such as a hold for another ticket's run or release. | Needs Bullpen's release-hold events (which release waited, for which ticket, how long), synced into Boardroom. Until then every day is unknown. |

## Assumptions to check against live data

- Workbench `tasks` carry `title`, `labels` (list or comma-separated text), `status`, `created_at` and `completed_at`. `usage` records carry `task_id` and `created_at` (or `day`).
- The agent actor is any non-human actor, as for the completion and test-policy series. The human is `BOARDROOM_HUMAN_ACTOR`.
- Bullpen's read API answers Boardroom's fetch. If it only serves callers with a Bullpen session, leave `BOARDROOM_BULLPEN_URL` unset and have Bullpen post the view instead.
- World restarts reach Boardroom through `POST /restarts` or the controller log, with a service name starting `world`.

## Pictures

| | Desktop | Phone |
| --- | --- | --- |
| Before: no process-review series on `/okr` | ![Before, desktop](process-okrs/before-desktop.png) | ![Before, phone](process-okrs/before-phone.png) |
| After, with demo findings | ![After, desktop](process-okrs/after-desktop.png) | ![After, phone](process-okrs/after-phone.png) |

The pictures use made-up demo values, not real measurements.
