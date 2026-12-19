"""Daily OKR rules, ported from the Mac-side Workbench snapshot scripts. Pure functions, no I/O.

Each rule turns raw inputs (GitHub Actions jobs and runs, synced Workbench records, service
restarts) into rows {"day", "metric", "value", "detail"}, one per metric per UTC day. A value
of None means the day had nothing to measure.
"""

from __future__ import annotations

import bisect
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

DECILES = 10
DAY = timedelta(days=1)

PICKUP_P50 = "runner_pickup_seconds_p50"
PICKUP_P90 = "runner_pickup_seconds_p90"
PEAK_QUEUE_P90 = "runner_queue_seconds_at_peak_p90"
RUNNER_SUCCESS = "runner_success_pct"
MINUTES_SHARE = "runner_minutes_share_pct"
CI_PER_PR_MEDIAN = "ci_minutes_per_pr_median"
CI_PER_PR_P90 = "ci_minutes_per_pr_p90"
AGENT_COMPLETION = "agent_clean_completion_pct"
AUTH_COVERAGE = "auth_coverage_pct"
RECOVERY_MEAN = "recovery_seconds_mean"

PICKUP_RULE = (
    "Pickup time of a runner-label job = started_at minus created_at (GitHub job timestamps). "
    "Daily p50 and p90 by the UTC day the job started. Jobs that never started are counted in the detail."
)
RUNNER_LOST_MARKERS = ("lost communication with the server", "received a shutdown signal", "was not acquired by runner")
SETUP_STEP = "Set up job"
FAILED_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
RUNNER_FAILURE_RULE = (
    "A job counts as a runner failure only if GitHub loses the runner (runner lost communication, "
    "shut down mid-job or was never acquired) or the job dies during runner setup (its 'Set up job' "
    "step did not succeed). Every other failure is a code failure and is left out. "
    "Rate = succeeded / (succeeded + runner failures), runner-label jobs, by UTC day the job finished. "
    "Cancelled and skipped jobs are not counted."
)
MINUTES_SHARE_RULE = (
    "Share of Actions job minutes (started_at to completed_at) that ran on the runner label, out of all "
    "job minutes (runner label, GitHub-hosted and other self-hosted), by UTC day the job finished."
)
GREEN_CONCLUSIONS = ("success", "skipped", "neutral")
CI_PER_PR_RULE = (
    "Per pull request: from the first push (the first pull_request workflow run created for the PR) to the "
    "moment every workflow run on one head commit had finished green (success, skipped or neutral; a re-run "
    "that passes counts when it finishes). PRs that never went green are left out. Day = UTC day the PR "
    "went green. Only runs created in the window are seen, so a PR first pushed before it counts from its "
    "first run inside the window."
)
PEAK_RULE = (
    "Peak: every runner slot is busy, i.e. runner-label jobs in progress (GitHub started_at to completed_at) "
    "number at least max_runners while at least one runner-label job is queued. A job counts when it was "
    "waiting (created_at to started_at) at some moment of peak; its queue wait is started_at minus created_at. "
    "p90 per UTC day the job started."
)
CLAIM_STARTS = ("claim", "claim_resumed")
HUMAN_EDITS = ("updated", "completed_retroactively")
COMPLETION_RULE = (
    "An agent task completes cleanly when it reaches done with no retry and no manual fix. Retry: the task "
    "was claimed more than once (a new claim or resumed claim after a release, a block, an expired lease, a "
    "takeover or changes requested). Manual fix: a human edit to the task or its result (any field, status "
    "included) from the moment it reached done until 24 hours later. Comments and review approvals are not "
    "edits. Rate = clean / agent tasks that reached done that UTC day; an agent task is one an agent claimed "
    "at least once. A day stays provisional until 24 hours after it ends."
)
AUTH_COVERAGE_RULE = (
    "Share of Workbench API requests that were authenticated, reads included, per UTC day: "
    "authenticated / (authenticated + unauthenticated)."
)
RECOVERY_RULE = (
    "Time to recover after a runner or controller restart: from the restart (process start, or host boot) to "
    "the first health check 200 or first job. Daily mean of recovered restarts by the UTC day of the restart; "
    "restarts not yet recovered are counted in the detail."
)


def parse_time(value: Any) -> datetime | None:
    """Accept ISO-8601 text (Z or offset) or Unix seconds; return an aware UTC datetime."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    if isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return None


def day_of(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def window_days(now: datetime, days: int) -> list[str]:
    return [day_of(now - DAY * back) for back in range(days - 1, -1, -1)]


def p90(values: list[float]) -> float:
    return statistics.quantiles(values, n=DECILES, method="inclusive")[8] if len(values) > 1 else values[0]


def _row(day: str, metric: str, value: float | None, detail: dict[str, Any]) -> dict[str, Any]:
    return {"day": day, "metric": metric, "value": None if value is None else round(value, 1), "detail": detail}


def _on_label(job: dict[str, Any], label: str) -> bool:
    return label in (job.get("labels") or [])


def pickup_rows(jobs: Iterable[dict[str, Any]], label: str, days: list[str]) -> list[dict[str, Any]]:
    waits: dict[str, list[float]] = {}
    never_started = 0
    for job in jobs:
        if not _on_label(job, label):
            continue
        created, started = parse_time(job.get("created_at")), parse_time(job.get("started_at"))
        if created is None:
            continue
        if started is None:
            never_started += job.get("status") == "completed"
            continue
        waits.setdefault(day_of(started), []).append(max(0.0, (started - created).total_seconds()))
    rows = []
    for day in days:
        seconds = waits.get(day, [])
        detail = {"jobs": len(seconds), "rule": PICKUP_RULE}
        if day == days[-1]:
            detail["never_started_in_window"] = never_started
        rows.append(_row(day, PICKUP_P50, statistics.median(seconds) if seconds else None, detail))
        rows.append(_row(day, PICKUP_P90, p90(seconds) if seconds else None, detail))
    return rows


def runner_outcome(job: dict[str, Any], messages: list[str]) -> str | None:
    conclusion = job.get("conclusion")
    if conclusion == "success":
        return "ok"
    if conclusion not in (*FAILED_CONCLUSIONS, "cancelled"):
        return None
    if any(marker in message.lower() for message in messages for marker in RUNNER_LOST_MARKERS):
        return "runner"
    if conclusion == "cancelled":
        return None
    setup = next((step for step in job.get("steps") or [] if step.get("name") == SETUP_STEP), None)
    return "code" if setup and setup.get("conclusion") == "success" else "runner"


def needs_annotations(job: dict[str, Any], label: str) -> bool:
    return _on_label(job, label) and bool(job.get("completed_at")) and job.get("conclusion") in (*FAILED_CONCLUSIONS, "cancelled")


def runner_success_rows(
    jobs: Iterable[dict[str, Any]], annotations: dict[Any, list[str] | None], label: str, days: list[str]
) -> list[dict[str, Any]]:
    counts: dict[str, dict[str, int]] = {}
    for job in jobs:
        completed = parse_time(job.get("completed_at"))
        if not _on_label(job, label) or completed is None:
            continue
        messages = annotations.get(job.get("id"), []) if needs_annotations(job, label) else []
        outcome = runner_outcome(job, messages or [])
        if outcome:
            day = counts.setdefault(day_of(completed), {"ok": 0, "runner": 0, "code": 0, "unchecked": 0})
            day[outcome] += 1
            day["unchecked"] += messages is None and outcome == "code"
    rows = []
    for day in days:
        tally = counts.get(day, {"ok": 0, "runner": 0, "code": 0, "unchecked": 0})
        counted = tally["ok"] + tally["runner"]
        detail = {
            "succeeded": tally["ok"],
            "runner_failures": tally["runner"],
            "code_failures_excluded": tally["code"],
            "code_failures_unchecked": tally["unchecked"],
            "rule": RUNNER_FAILURE_RULE,
        }
        rows.append(_row(day, RUNNER_SUCCESS, 100 * tally["ok"] / counted if counted else None, detail))
    return rows


def minutes_share_rows(jobs: Iterable[dict[str, Any]], label: str, days: list[str]) -> list[dict[str, Any]]:
    minutes: dict[str, dict[str, float]] = {}
    for job in jobs:
        started, completed = parse_time(job.get("started_at")), parse_time(job.get("completed_at"))
        if started is None or completed is None:
            continue
        labels = job.get("labels") or []
        kind = "runner_label" if label in labels else "other_self_hosted" if "self-hosted" in labels else "github_hosted"
        day = minutes.setdefault(day_of(completed), {"runner_label": 0.0, "github_hosted": 0.0, "other_self_hosted": 0.0})
        day[kind] += (completed - started).total_seconds() / 60
    rows = []
    for day in days:
        split = minutes.get(day, {"runner_label": 0.0, "github_hosted": 0.0, "other_self_hosted": 0.0})
        total = sum(split.values())
        detail = {f"{key}_minutes": round(value, 1) for key, value in split.items()}
        detail["rule"] = MINUTES_SHARE_RULE
        rows.append(_row(day, MINUTES_SHARE, 100 * split["runner_label"] / total if total else None, detail))
    return rows


def _push_to_green(heads: dict[str, dict[str, Any]]) -> tuple[datetime, float] | None:
    green = [head["last"] for head in heads.values() if head["ok"]]
    if not green:
        return None
    first_push, first_green = min(head["first"] for head in heads.values()), min(green)
    return first_green, (first_green - first_push).total_seconds() / 60


def ci_per_pr_rows(runs: Iterable[tuple[str, dict[str, Any]]], days: list[str]) -> list[dict[str, Any]]:
    prs: dict[str, dict[str, dict[str, Any]]] = {}
    for repo, run in runs:
        created, updated = parse_time(run.get("created_at")), parse_time(run.get("updated_at"))
        if run.get("event") != "pull_request" or created is None or updated is None or not run.get("head_sha"):
            continue
        numbers = [pr.get("number") for pr in run.get("pull_requests") or []]
        key = f"{repo}#{numbers[0]}" if numbers else f"{repo}@{run.get('head_branch')}"
        head = prs.setdefault(key, {}).setdefault(run["head_sha"], {"first": created, "last": updated, "ok": True})
        head["first"] = min(head["first"], created)
        head["last"] = max(head["last"], updated)
        head["ok"] = head["ok"] and run.get("status") in (None, "completed") and run.get("conclusion") in GREEN_CONCLUSIONS
    by_day: dict[str, list[float]] = {}
    for heads in prs.values():
        result = _push_to_green(heads)
        if result:
            by_day.setdefault(day_of(result[0]), []).append(result[1])
    rows = []
    for day in days:
        minutes = by_day.get(day, [])
        detail = {"prs": len(minutes), "rule": CI_PER_PR_RULE}
        rows.append(_row(day, CI_PER_PR_MEDIAN, statistics.median(minutes) if minutes else None, detail))
        rows.append(_row(day, CI_PER_PR_P90, p90(minutes) if minutes else None, detail))
    return rows


def peak_windows(
    intervals: list[tuple[datetime, datetime | None, datetime | None]], max_runners: int, now: datetime
) -> list[tuple[datetime, datetime]]:
    changes: dict[datetime, list[int]] = {}
    for created, started, completed in intervals:
        stopped = completed or now
        queue_end = started or stopped
        steps = [(created, 0, 1), (queue_end, 0, -1)]
        if started:
            steps += [(started, 1, 0), (stopped, -1, 0)]
        for moment, busy, queued in steps:
            change = changes.setdefault(moment, [0, 0])
            change[0] += busy
            change[1] += queued
    windows: list[tuple[datetime, datetime]] = []
    busy, queued, opened = 0, 0, None
    for moment in sorted(changes):
        busy, queued = busy + changes[moment][0], queued + changes[moment][1]
        at_peak = busy >= max_runners and queued > 0
        if at_peak and opened is None:
            opened = moment
        elif not at_peak and opened is not None:
            windows.append((opened, moment))
            opened = None
    if opened is not None and now > opened:
        windows.append((opened, now))
    return windows


def _queued_at_peak(created: datetime, started: datetime, windows: list[tuple[datetime, datetime]]) -> bool:
    index = bisect.bisect_left([window[0] for window in windows], started) - 1
    return index >= 0 and windows[index][1] > created


def _peak_minutes_on(day: str, windows: list[tuple[datetime, datetime]]) -> float:
    start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    end = start + DAY
    seconds = sum(max(0.0, (min(close, end) - max(open_, start)).total_seconds()) for open_, close in windows)
    return round(seconds / 60, 1)


def peak_queue_rows(
    jobs: Iterable[dict[str, Any]], label: str, max_runners: int, now: datetime, days: list[str]
) -> list[dict[str, Any]]:
    intervals = []
    for job in jobs:
        created = parse_time(job.get("created_at"))
        if _on_label(job, label) and created is not None:
            intervals.append((created, parse_time(job.get("started_at")), parse_time(job.get("completed_at"))))
    windows = peak_windows(intervals, max_runners, now)
    waits: dict[str, list[float]] = {}
    for created, started, _ in intervals:
        if started and started > created and _queued_at_peak(created, started, windows):
            waits.setdefault(day_of(started), []).append((started - created).total_seconds())
    rows = []
    for day in days:
        seconds = waits.get(day, [])
        detail = {"jobs": len(seconds), "peak_minutes": _peak_minutes_on(day, windows), "max_runners": max_runners,
                  "rule": PEAK_RULE}
        rows.append(_row(day, PEAK_QUEUE_P90, p90(seconds) if seconds else None, detail))
    return rows


def completion_rows(
    tasks: Iterable[dict[str, Any]], events: Iterable[dict[str, Any]], human: str, now: datetime, days: list[str]
) -> list[dict[str, Any]]:
    by_task: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_task.setdefault(str(event.get("task_id")), []).append(event)
    tally = {day: {"done": 0, "clean": 0, "retried": 0, "manually_fixed": 0, "not_agent": 0} for day in days}
    for task in tasks:
        completed = parse_time(task.get("completed_at"))
        if task.get("status") != "done" or completed is None or day_of(completed) not in tally:
            continue
        row = tally[day_of(completed)]
        task_events = by_task.get(str(task.get("id")), [])
        claims = [event for event in task_events if event.get("kind") in CLAIM_STARTS]
        if not any(event.get("actor") != human for event in claims):
            row["not_agent"] += 1
            continue
        fixed = False
        for event in task_events:
            moment = parse_time(event.get("created_at"))
            if (event.get("actor") == human and event.get("kind") in HUMAN_EDITS and moment is not None
                    and completed <= moment <= completed + DAY):
                fixed = True
        retried = len(claims) > 1
        row["done"] += 1
        row["retried"] += retried
        row["manually_fixed"] += fixed
        row["clean"] += not (retried or fixed)
    rows = []
    for day in days:
        counts = tally[day]
        ends = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + DAY
        detail = {**counts, "provisional": ends + DAY > now, "rule": COMPLETION_RULE}
        rows.append(_row(day, AGENT_COMPLETION, 100 * counts["clean"] / counts["done"] if counts["done"] else None, detail))
    return rows


def auth_coverage_rows(counters: Iterable[dict[str, Any]], days: list[str]) -> list[dict[str, Any]]:
    by_day: dict[str, dict[str, int]] = {}
    for item in counters:
        day = str(item.get("day") or item.get("id") or "")[:10]
        authenticated, unauthenticated = item.get("authenticated"), item.get("unauthenticated")
        if isinstance(authenticated, int) and isinstance(unauthenticated, int):
            by_day[day] = {"authenticated": authenticated, "unauthenticated": unauthenticated}
    rows = []
    for day in days:
        counts = by_day.get(day, {"authenticated": 0, "unauthenticated": 0})
        total = counts["authenticated"] + counts["unauthenticated"]
        rows.append(_row(day, AUTH_COVERAGE, 100 * counts["authenticated"] / total if total else None,
                         {**counts, "rule": AUTH_COVERAGE_RULE}))
    return rows


def recovery_rows(restarts: Iterable[dict[str, Any]], days: list[str]) -> list[dict[str, Any]]:
    by_day: dict[str, dict[str, Any]] = {}
    for restart in restarts:
        started, ready = parse_time(restart.get("started_at")), parse_time(restart.get("ready_at"))
        if started is None:
            continue
        day = by_day.setdefault(day_of(started), {"seconds": [], "not_recovered": 0, "services": set()})
        day["services"].add(restart.get("service"))
        if ready is None:
            day["not_recovered"] += 1
        else:
            day["seconds"].append((ready - started).total_seconds())
    rows = []
    for day in days:
        entry = by_day.get(day, {"seconds": [], "not_recovered": 0, "services": set()})
        seconds = entry["seconds"]
        detail = {"recovered": len(seconds), "not_recovered": entry["not_recovered"],
                  "services": sorted(str(name) for name in entry["services"]), "rule": RECOVERY_RULE}
        rows.append(_row(day, RECOVERY_MEAN, sum(seconds) / len(seconds) if seconds else None, detail))
    return rows
