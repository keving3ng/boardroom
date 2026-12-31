"""Daily OKR rules, ported from the Mac-side Workbench snapshot scripts. Pure functions, no I/O.

Each rule turns raw inputs (GitHub Actions jobs and runs, synced Workbench records, service
restarts) into rows {"day", "metric", "value", "detail"}, one per metric per UTC day. A value
of None means the day had nothing to measure.
"""

from __future__ import annotations

import bisect
import json
import re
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
    "Daily p50 and p90 by the UTC day the job started. Skipped jobs are left out. Jobs that never got a runner "
    "are counted in the detail."
)
RUNNER_LOST_MARKERS = ("lost communication with the server", "received a shutdown signal", "was not acquired by runner")
SETUP_STEP = "Set up job"
WAITING_STATUSES = ("queued", "waiting", "pending", "requested")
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
BRANCH_REUSED_AFTER = timedelta(days=7)
CI_PER_PR_RULE = (
    "Per pull request: from the first push (the first pull_request workflow run created for the PR) to the "
    "moment every workflow run on one head commit had finished green (success, skipped or neutral; a re-run "
    "that passes counts when it finishes). Runs created on a later UTC day than the one a commit went green on "
    "do not change it. PRs that never went green are left out. Each PR counts once, on the UTC day it first "
    "went green. Runs are stored as they are seen, so a PR first pushed before collection started counts from "
    "its first stored run. A run whose PR number GitHub does not give belongs to the PR of the previous run on "
    "its branch, or to a new PR after 7 days without a run."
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
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        except (OverflowError, ValueError):
            return None
    return None


def day_of(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d")


def window_days(now: datetime, days: int) -> list[str]:
    return [day_of(now - DAY * back) for back in range(days - 1, -1, -1)]


def p90(values: list[float]) -> float:
    return statistics.quantiles(values, n=DECILES, method="inclusive")[8] if len(values) > 1 else values[0]


def _row(day: str, metric: str, value: float | None, detail: dict[str, Any]) -> dict[str, Any]:
    return {"day": day, "metric": metric, "value": None if value is None else round(value, 1), "detail": detail}


class PartialRun(Exception):
    """A collector computed its rows but one input failed: store the rows, then record the run as failed."""

    def __init__(self, rows: list[dict[str, Any]], cause: Exception) -> None:
        super().__init__(str(cause))
        self.rows = rows
        self.cause = cause


def _traced(row: dict[str, Any], sources: list[str], visible: set[str]) -> dict[str, Any]:
    return {**row, "sources": sorted(sources), "visible": visible}


def _on_label(job: dict[str, Any], label: str) -> bool:
    return label in (job.get("labels") or [])


def _runner_start(job: dict[str, Any]) -> datetime | None:
    if job.get("status") in WAITING_STATUSES or not job.get("runner_name"):
        return None
    return parse_time(job.get("started_at"))


def pickup_rows(jobs: Iterable[dict[str, Any]], label: str, days: list[str]) -> list[dict[str, Any]]:
    waits: dict[str, list[float]] = {}
    never_started = 0
    for job in jobs:
        if not _on_label(job, label) or job.get("conclusion") == "skipped":
            continue
        created, started = parse_time(job.get("created_at")), _runner_start(job)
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


def _green_at(head: list[dict[str, Any]]) -> datetime | None:
    """When every run on one commit had finished green; runs from a day after that do not count. In created order."""
    last = head[0]["updated"]
    for run in head:
        if day_of(run["created"]) > day_of(last):
            break
        if not run["ok"]:
            return None
        last = max(last, run["updated"])
    return last


def _push_to_green(runs: list[dict[str, Any]]) -> tuple[datetime, float, list[str]] | None:
    heads: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        heads.setdefault(run["sha"], []).append(run)
    green = [moment for moment in map(_green_at, heads.values()) if moment is not None]
    if not green:
        return None
    first_push, first_green = min(run["created"] for run in runs), min(green)
    return first_green, (first_green - first_push).total_seconds() / 60, [run["id"] for run in runs]


def _runs_by_pr(runs: Iterable[tuple[str, dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    """Group pull_request runs by PR: by number, else by commit, else by branch while it stays in use."""
    branches: dict[tuple[str, Any], list[dict[str, Any]]] = {}
    for repo, run in runs:
        created, updated = parse_time(run.get("created_at")), parse_time(run.get("updated_at"))
        if run.get("event") != "pull_request" or created is None or updated is None or not run.get("head_sha"):
            continue
        ok = run.get("status") in (None, "completed") and run.get("conclusion") in GREEN_CONCLUSIONS
        number = next((pr.get("number") for pr in run.get("pull_requests") or []), None)
        branches.setdefault((repo, run.get("head_branch")), []).append(
            {"id": f"run:{repo}:{run.get('id')}", "sha": run["head_sha"], "created": created, "updated": updated, "ok": ok,
             "number": number})
    prs: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for (repo, branch), found in branches.items():
        found.sort(key=lambda run: run["created"])
        number_by_sha = {run["sha"]: run["number"] for run in reversed(found) if run["number"] is not None}
        key, previous = None, None
        for run in found:
            number = run["number"] if run["number"] is not None else number_by_sha.get(run["sha"])
            if number is not None:
                key = (repo, number)
            elif previous is None or run["created"] - previous > BRANCH_REUSED_AFTER:
                key = (repo, branch, run["created"])
            previous = run["created"]
            prs.setdefault(key, []).append(run)
    return [sorted(found, key=lambda run: run["created"]) for found in prs.values()]


def ci_per_pr_rows(runs: Iterable[tuple[str, dict[str, Any]]], days: list[str]) -> list[dict[str, Any]]:
    by_day: dict[str, list[float]] = {}
    sources: dict[str, list[str]] = {}
    visible: set[str] = set()
    for pr_runs in _runs_by_pr(runs):
        visible.update(run["id"] for run in pr_runs)
        result = _push_to_green(pr_runs)
        if result:
            by_day.setdefault(day_of(result[0]), []).append(result[1])
            sources.setdefault(day_of(result[0]), []).extend(result[2])
    rows = []
    for day in days:
        minutes = by_day.get(day, [])
        detail = {"prs": len(minutes), "rule": CI_PER_PR_RULE}
        for metric, value in ((CI_PER_PR_MEDIAN, statistics.median(minutes) if minutes else None),
                              (CI_PER_PR_P90, p90(minutes) if minutes else None)):
            rows.append(_traced(_row(day, metric, value, detail), sources.get(day, []), visible))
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
            intervals.append((created, _runner_start(job), parse_time(job.get("completed_at"))))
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
    visible: set[str] = set()
    for event in events:
        by_task.setdefault(str(event.get("task_id")), []).append(event)
        if event.get("kind") in CLAIM_STARTS:
            visible.add(f"claim:{event.get('id')}:{human}")
    sources: dict[str, list[str]] = {day: [] for day in days}
    tally = {day: {"done": 0, "clean": 0, "retried": 0, "manually_fixed": 0, "not_agent": 0} for day in days}
    for task in tasks:
        visible.add(f"task:{task.get('id')}")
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
        sources[day_of(completed)] += [f"task:{task.get('id')}",
                                       *(f"claim:{event.get('id')}:{human}" for event in claims)]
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
        value = 100 * counts["clean"] / counts["done"] if counts["done"] else None
        rows.append(_traced(_row(day, AGENT_COMPLETION, value, detail), sources[day], visible))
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
        row = _row(day, AUTH_COVERAGE, 100 * counts["authenticated"] / total if total else None,
                   {**counts, "rule": AUTH_COVERAGE_RULE})
        rows.append({**row, "retract": day in by_day and not total})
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


# Agent runs blocked by test policy (BENCH-229, migrated from Workbench's /api/okr/test-restrictions).
POLICY_BLOCKS = "test_policy_blocked_runs"
POLICY_BLOCKS_7D = "test_policy_blocked_runs_7d"
POLICY_COVERAGE = "test_policy_block_coverage_pct"
POLICY_INSTRUMENTED_SINCE = "2026-12-19"
POLICY_WINDOW_DAYS = 7
BLOCK_CLASSIFIED = "agent_block_classified"
TEST_POLICY = "test_policy"
OUTAGE = "outage"
PRODUCT_ASSERTION = "product_assertion"
RUN_START = "claim"
RUN_RESUME = "claim_resumed"
SAME_WRITE_SECONDS = 5.0
# Workbench's classifier (workbench/test_restrictions.py at BENCH-229), unchanged.
TEST_RESTRICTION = re.compile(
    r'\b(?:test(?:s| suite)?(?: line| file| case| loc| size)? (?:budget|ceiling|cap)|'
    r'max test (?:lines|files|cases)|duplicate test (?:name|method)s?|'
    r'test suite breaks the testing rules|test (?:lines|files|cases), budget|'
    r'test (?:suite|loc) (?:is .{1,35}over|exceeds)|'
    r'(?:snapshots?|skipped tests?) (?:banned|forbidden|not allowed)|'
    r'test (?:policy|restriction)s? (?:blocked|rejected|prevented)|'
    r'test (?:lines|cases|files) (?:exceed|over))\b',
    re.IGNORECASE,
)
OUTAGE_WORDING = re.compile(
    r'\b(?:outage|(?:is|was|went|service|server|host) down|unavailable|unreachable|not reachable|connection (?:refused|reset)|timed? ?out|'
    r'(?:http|status) 50[0-4]|50[234] (?:bad gateway|service unavailable|gateway timeout)|rate.?limit(?:ed)?|'
    r'dns|network (?:error|failure)|runner (?:lost|offline)|lost communication|no runners?)\b',
    re.IGNORECASE,
)
ASSERTION_WORDING = re.compile(
    r'\b(?:assertion ?error|assertion (?:failed|failure)|assert(?:ion)?s? fail(?:ed|s|ing)?|'
    r'(?:product|unit|integration|regression)? ?tests? (?:fail(?:ed|s|ing)?|red)|failing (?:tests?|assertions?))\b',
    re.IGNORECASE,
)
POLICY_RULE = (
    "Agent runs blocked by test policy (BENCH-229): a run is one agent's claim of a task, from its claim to the "
    "next fresh claim of that task; resumes stay in the same run, so retries within a run count once. A run "
    "counts on the UTC day of its first test-policy block. A block is an agent_block_classified event from "
    "Workbench. Its blocker reason, when Boardroom can read it, is re-checked with Workbench's classifier: "
    "outages (service down, timeouts, 5xx, rate limits, lost runners) and failing product assertions are "
    "excluded even when the wording also names a test budget. Without a reason, Workbench's own category is "
    "used. Days before the classifier went live (2026-12-19) or after the last successful Workbench sync have "
    "no evidence and stay unknown, never zero."
)
POLICY_7D_RULE = (
    "Sum of the daily count of agent runs blocked by test policy over the seven UTC days ending that day. "
    "Unknown unless all seven days have evidence; the detail keeps the partial sum and how many days are known. "
    "Parity with BENCH-229: bench_229_blocked is what Workbench's report counts for the same seven days (one per "
    "test-policy block event); it equals this count plus retries deduplicated within a run plus blocks re-classified "
    "as outages or product assertions, minus blocks re-classified as test policy from their reason. parity_ok says "
    "whether that holds (a run whose blocks span midnight can shift one count between days)."
)
POLICY_COVERAGE_RULE = (
    "Measurement coverage: share of blocked agent runs that day whose block Boardroom could classify (a "
    "Workbench category or a readable blocker reason). Blocks without one (an agent moving a task to blocked "
    "with no agent_block_classified event) are not counted in the daily value."
)


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def blocker_reason(blocker: Any) -> str | None:
    blocker = _json(blocker)
    if isinstance(blocker, dict):
        parts = [_text(blocker.get(key)) for key in ("reason", "cause")]
        reason = " ".join(part for part in parts if part)
        return reason or None
    return None


def classify_block(reason: str | None, workbench_category: str | None) -> str | None:
    """test_policy, outage, product_assertion or other; None when there is no evidence at all."""
    if reason is None:
        return workbench_category if workbench_category in (TEST_POLICY, "other") else None
    plain = reason.replace("-", " ").replace("_", " ")
    if OUTAGE_WORDING.search(plain):
        return OUTAGE
    if TEST_RESTRICTION.search(plain):
        return TEST_POLICY
    if ASSERTION_WORDING.search(plain):
        return PRODUCT_ASSERTION
    return "other"


def _block_reason(event: dict[str, Any], timeline: list[dict[str, Any]], position: int, task: dict[str, Any] | None,
                  last_block: bool) -> str | None:
    moment = parse_time(event.get("created_at"))
    for other in timeline:
        if other.get("kind") != "updated" or other.get("actor") != event.get("actor"):
            continue
        when = parse_time(other.get("created_at"))
        changes = _json(other.get("body"))
        if (when and moment and abs((when - moment).total_seconds()) <= SAME_WRITE_SECONDS
                and isinstance(changes, dict) and changes.get("status") == "blocked"):
            reason = blocker_reason(changes.get("blocker"))
            if reason:
                return reason
    for other in timeline[position + 1:]:
        if other.get("kind") == BLOCK_CLASSIFIED:
            break
        body = _json(other.get("body"))
        if other.get("kind") == RUN_RESUME and isinstance(body, dict) and body.get("from") == "blocked":
            return blocker_reason(body.get("blocker"))
    if last_block and task and task.get("status") == "blocked":
        return blocker_reason(task.get("blocker"))
    return None


def _ordered(events: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_task: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        if parse_time(event.get("created_at")) is not None:
            by_task.setdefault(str(event.get("task_id")), []).append(event)
    for timeline in by_task.values():
        timeline.sort(key=lambda event: (parse_time(event["created_at"]), str(event.get("id", ""))))
    return by_task


def blocked_runs(tasks: Iterable[dict[str, Any]], events: Iterable[dict[str, Any]],
                 human: str | None = None) -> list[dict[str, Any]]:
    """Every agent run that was blocked, with its first block day, category and the raw block events."""
    task_by_id = {str(task.get("id")): task for task in tasks}
    runs: list[dict[str, Any]] = []
    for task_id, timeline in _ordered(events).items():
        open_runs: dict[str, dict[str, Any]] = {}
        blocks = [index for index, event in enumerate(timeline) if event.get("kind") == BLOCK_CLASSIFIED]
        for index, event in enumerate(timeline):
            actor, kind = event.get("actor"), event.get("kind")
            if actor is None or actor == human:
                continue
            if kind == RUN_START:
                open_runs.pop(actor, None)
                continue
            if kind != BLOCK_CLASSIFIED:
                continue
            reason = _block_reason(event, timeline, index, task_by_id.get(task_id), index == blocks[-1])
            category = classify_block(reason, _text(event.get("body")).strip() or None)
            day = day_of(parse_time(event["created_at"]))
            run = open_runs.get(actor)
            if run is None:
                run = {"task_id": task_id, "actor": actor, "day": day, "categories": [], "workbench": []}
                open_runs[actor] = run
                runs.append(run)
            run["categories"].append((day, category, reason is not None))
            run["workbench"].append((day, _text(event.get("body")).strip()))
    for run in runs:
        policy_days = [day for day, category, _ in run["categories"] if category == TEST_POLICY]
        known = [category for _, category, _ in run["categories"] if category is not None]
        if policy_days:
            run["category"], run["day"] = TEST_POLICY, policy_days[0]
        elif known:
            run["category"] = OUTAGE if OUTAGE in known else PRODUCT_ASSERTION if PRODUCT_ASSERTION in known else known[0]
        else:
            run["category"] = None
        run["reason_known"] = any(has_reason for _, _, has_reason in run["categories"])
    return runs


def _unclassified_blocks(events: Iterable[dict[str, Any]], human: str | None) -> dict[str, int]:
    """Agent moves to blocked that have no agent_block_classified event within the same write."""
    counts: dict[str, int] = {}
    for timeline in _ordered(events).values():
        classified = [parse_time(event["created_at"]) for event in timeline if event.get("kind") == BLOCK_CLASSIFIED]
        for event in timeline:
            changes = _json(event.get("body")) if event.get("kind") == "updated" else None
            if (not isinstance(changes, dict) or changes.get("status") != "blocked" or event.get("actor") in (None, human)):
                continue
            moment = parse_time(event["created_at"])
            if not any(abs((moment - other).total_seconds()) <= SAME_WRITE_SECONDS for other in classified):
                counts[day_of(moment)] = counts.get(day_of(moment), 0) + 1
    return counts


def policy_block_rows(tasks: Iterable[dict[str, Any]], events: Iterable[dict[str, Any]], human: str | None,
                      synced_through: datetime | None, now: datetime, days: list[str]) -> list[dict[str, Any]]:
    events = list(events)
    runs = blocked_runs(tasks, events, human)
    unclassified = _unclassified_blocks(events, human)
    first = datetime.fromisoformat(days[0]).date() - timedelta(days=POLICY_WINDOW_DAYS - 1)
    span = [(first + timedelta(days=n)).isoformat() for n in range((datetime.fromisoformat(days[-1]).date() - first).days + 1)]
    empty = {"blocked_runs": 0, TEST_POLICY: 0, OUTAGE: 0, PRODUCT_ASSERTION: 0, "other": 0, "unclassified": 0,
             "reason_known": 0, "bench_229_blocked": 0, "bench_229_observed": 0, "retries_deduplicated": 0,
             "reclassified_out": 0, "reclassified_in": 0}
    tally = {day: dict(empty) for day in span}
    for run in runs:
        for day, category in run["workbench"]:
            if day in tally:
                tally[day]["bench_229_observed"] += 1
                tally[day]["bench_229_blocked"] += category == TEST_POLICY
        counts = tally.get(run["day"])
        if counts is None:
            continue
        counts["blocked_runs"] += 1
        counts[run["category"] or "unclassified"] += 1
        counts["reason_known"] += run["reason_known"]
        flagged = sum(category == TEST_POLICY for _, category in run["workbench"])
        if run["category"] == TEST_POLICY:
            counts["retries_deduplicated"] += max(flagged - 1, 0)
            counts["reclassified_in"] += flagged == 0
        else:
            counts["reclassified_out"] += flagged
    for day, count in unclassified.items():
        if day in tally:
            tally[day]["blocked_runs"] += count
            tally[day]["unclassified"] += count
    daily: dict[str, float | None] = {}
    restated: set[str] = set()
    details: dict[str, dict[str, Any]] = {}
    for day in span:
        starts = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
        ends = starts + DAY
        counts = tally[day]
        if day < POLICY_INSTRUMENTED_SINCE:
            evidence = "before the classifier went live"
        elif synced_through is None or synced_through <= starts:
            evidence = "no successful Workbench sync covers this day"
        elif counts["blocked_runs"] and counts["unclassified"] == counts["blocked_runs"]:
            evidence = "blocks seen but none classified"
            restated.add(day)
        else:
            evidence = None
        partial = synced_through is not None and synced_through < ends and evidence is None
        daily[day] = None if evidence else counts[TEST_POLICY]
        details[day] = {**counts, "evidence": "ok" if evidence is None else "unknown: " + evidence,
                        "partial_day": partial, "synced_through": None if synced_through is None else
                        synced_through.isoformat().replace("+00:00", "Z"),
                        "coverage_pct": None if not counts["blocked_runs"] else
                        round(100 * (counts["blocked_runs"] - counts["unclassified"]) / counts["blocked_runs"], 1)}
    rows = []
    for day in days:
        detail = details[day]
        rows.append({**_row(day, POLICY_BLOCKS, daily[day], {**detail, "rule": POLICY_RULE}), "retract": day in restated})
        window = span[span.index(day) - POLICY_WINDOW_DAYS + 1: span.index(day) + 1]
        known = [daily[d] for d in window if daily[d] is not None]
        keys = ("bench_229_blocked", "bench_229_observed", TEST_POLICY, "retries_deduplicated", "reclassified_out",
                "reclassified_in")
        bench = {key: sum(tally[d][key] for d in window) for key in keys}
        bench["parity_ok"] = bench["bench_229_blocked"] == (bench[TEST_POLICY] + bench["retries_deduplicated"]
                                                            + bench["reclassified_out"] - bench["reclassified_in"])
        weekly = _row(day, POLICY_BLOCKS_7D, sum(known) if len(known) == len(window) else None,
                      {"known_days": len(known), "days": len(window), "known_sum": sum(known),
                       "from": window[0], "to": window[-1], **bench, "rule": POLICY_7D_RULE})
        rows.append({**weekly, "retract": not restated.isdisjoint(window)})
        coverage = detail["coverage_pct"] if detail["evidence"] == "ok" or detail["evidence"].endswith("classified") else None
        rows.append(_row(day, POLICY_COVERAGE, coverage,
                         {key: detail[key] for key in ("blocked_runs", "unclassified", "reason_known", "evidence")}
                         | {"rule": POLICY_COVERAGE_RULE}))
    return rows
