"""Chart data for the OKR page: every OKR and every collector series with its full daily history."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from boardroom import collectors, okr_rules, process_review, store

STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {
    "/okr": ("okr.html", "text/html; charset=utf-8"),
    "/okr/app.js": ("okr.js", "text/javascript; charset=utf-8"),
    "/okr/app.css": ("okr.css", "text/css; charset=utf-8"),
    "/models": ("models.html", "text/html; charset=utf-8"),
    "/models/app.js": ("models.js", "text/javascript; charset=utf-8"),
    "/models/stats.js": ("stats.js", "text/javascript; charset=utf-8"),
    "/models/app.css": ("models.css", "text/css; charset=utf-8"),
}
LOWER = "lower"
HIGHER = "higher"
FAILING = "failing"
OVERDUE = "overdue"
SERIES = {
    okr_rules.PICKUP_P50: ("Runner job pickup time, median", "s", LOWER),
    okr_rules.PICKUP_P90: ("Runner job pickup time, p90", "s", LOWER),
    okr_rules.PEAK_QUEUE_P90: ("Runner queue time at peak, p90", "s", LOWER),
    okr_rules.RUNNER_SUCCESS: ("Runner job success rate", "%", HIGHER),
    okr_rules.MINUTES_SHARE: ("Actions minutes on the self-hosted runners", "%", HIGHER),
    okr_rules.CI_PER_PR_MEDIAN: ("CI time per PR, push to green, median", "min", LOWER),
    okr_rules.CI_PER_PR_P90: ("CI time per PR, push to green, p90", "min", LOWER),
    okr_rules.AGENT_COMPLETION: ("Agent tasks completed cleanly", "%", HIGHER),
    okr_rules.AUTH_COVERAGE: ("Authenticated Workbench API requests", "%", HIGHER),
    okr_rules.RECOVERY_MEAN: ("Time to recover after a restart, mean", "s", LOWER),
    okr_rules.POLICY_BLOCKS: ("Agent runs blocked by test policy, daily", "runs", LOWER),
    okr_rules.POLICY_BLOCKS_7D: ("Agent runs blocked by test policy, last 7 days", "runs", LOWER),
    okr_rules.POLICY_COVERAGE: ("Test-policy blocks measured (coverage)", "%", HIGHER),
    process_review.RESOLUTION_HOURS: ("Self-audit findings: verified resolution time, median", "h", LOWER),
    process_review.RECURRENCES: ("Self-audit findings that recurred, daily", "findings", LOWER),
    process_review.REOPENS: ("Self-audit findings reopened after a verified fix, daily", "findings", LOWER),
    process_review.OPEN_FINDINGS: ("Self-audit findings still open", "findings", LOWER),
    process_review.RECURRENCE_PCT: ("Self-audit findings that recurred, last 30 days", "%", LOWER),
    process_review.UNCHANGED_RETRIES: ("Agent retries with an unchanged blocker, daily", "retries", LOWER),
    process_review.UNAUTHORIZED_ACTIONS: ("Sensitive actions without approval, daily", "actions", LOWER),
    process_review.DUPLICATE_INFRA: ("Duplicate infra requests, daily", "requests", LOWER),
    process_review.WORLD_RECOVERY: ("World restarts that recovered automatically", "%", HIGHER),
    process_review.USAGE_COVERAGE: ("Agent runs with a usage record", "%", HIGHER),
    process_review.RELEASE_DELAYS: ("Releases delayed by unrelated work, daily", "releases", LOWER),
}


def static_file(path: str) -> tuple[bytes, str] | None:
    entry = STATIC_FILES.get(path)
    if entry is None:
        return None
    name, content_type = entry
    return (STATIC_DIR / name).read_bytes(), content_type


def _series_points(connection: sqlite3.Connection, metric: str) -> dict[str, dict[str, Any]]:
    rows = connection.execute(
        "SELECT day, value, detail FROM metric_values WHERE metric = ? ORDER BY day", (metric,)
    ).fetchall()
    return {row["day"]: {"day": row["day"], "value": row["value"], "detail": json.loads(row["detail"])} for row in rows}


def _direction(okr: dict[str, Any]) -> str:
    baseline, target = okr["baseline"], okr["target"]
    if baseline is not None and baseline != target:
        return LOWER if target < baseline else HIGHER
    known = SERIES.get(okr["metric"] or "")
    return known[2] if known else HIGHER


def _okr_chart(connection: sqlite3.Connection, okr: dict[str, Any]) -> dict[str, Any]:
    points = _series_points(connection, okr["metric"]) if okr["metric"] else {}
    for row in store.list_okr_values(connection, okr["id"]):
        points[row["day"]] = {**points.get(row["day"], {"detail": None}), "day": row["day"], "value": row["value"]}
    return {
        "key": f"okr-{okr['id']}",
        "okr_id": okr["id"],
        "objective": okr["objective"],
        "title": okr["key_result"],
        "metric": okr["metric"],
        "unit": okr["unit"] or (SERIES.get(okr["metric"] or "", ("", "", ""))[1]),
        "baseline": okr["baseline"],
        "target": okr["target"],
        "target_date": okr["target_date"],
        "better": _direction(okr),
        "points": [points[day] for day in sorted(points)],
    }


def _series_chart(connection: sqlite3.Connection, metric: str) -> dict[str, Any]:
    label, unit, better = SERIES.get(metric, (metric, "", HIGHER))
    points = _series_points(connection, metric)
    return {
        "key": f"metric-{metric}",
        "okr_id": None,
        "objective": None,
        "title": label,
        "metric": metric,
        "unit": unit,
        "baseline": None,
        "target": None,
        "target_date": None,
        "better": better,
        "points": [points[day] for day in sorted(points)],
    }


def _stale_metrics(connection: sqlite3.Connection, now: datetime | None) -> dict[str, dict[str, Any]]:
    """Every metric whose collector is failing or overdue, with why and when the collector last worked.

    last_error outlives the failed status: a retry sets the status to "running" and only a success clears the error.
    """
    metrics_of: dict[str, set[str]] = {}
    owned = {metric for metrics in collectors.JOB_METRICS.values() for metric in metrics}
    for row in connection.execute("SELECT DISTINCT metric, job FROM metric_values"):
        if row["metric"] not in owned:
            metrics_of.setdefault(row["job"], set()).add(row["metric"])
    stale = {}
    for job in collectors.collector_status(connection, now)["jobs"]:
        failing = job["last_status"] == "failed" or job["last_error"] is not None
        if failing or job["overdue"]:
            reason = {"reason": FAILING if failing else OVERDUE, "last_success_at": job["last_success_at"]}
            stale.update(dict.fromkeys([*job["metrics"], *metrics_of.get(job["job"], ())], reason))
    return stale


def okr_charts(connection: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    """OKRs first (in id order), then collector series that no OKR shows yet.

    A chart's "stale" is None unless the collector that feeds it is failing or overdue.
    """
    okrs = store.list_okrs(connection)
    linked = {okr["metric"] for okr in okrs if okr["metric"]}
    collected = set(collectors.list_metrics(connection))
    unlinked = [metric for metric in SERIES if metric not in linked]
    unlinked += sorted(collected - linked - set(SERIES))
    charts = [_okr_chart(connection, okr) for okr in okrs]
    charts += [_series_chart(connection, metric) for metric in unlinked]
    stale = _stale_metrics(connection, now)
    for chart in charts:
        chart["stale"] = stale.get(chart["metric"])
    return {"charts": charts}
