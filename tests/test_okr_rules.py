"""The OKR rules keep the results the Workbench snapshot scripts gave for the same inputs."""

import unittest
from datetime import datetime, timedelta, timezone

from boardroom import okr_rules

LABEL = "runner-x"
NOW = datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc)
DAYS = okr_rules.window_days(NOW, 7)
YESTERDAY = "2026-12-18"


def by(rows, metric):
    return {row["day"]: row for row in rows if row["metric"] == metric}


def timed_job(job_id, times, labels=("self-hosted", LABEL)):
    created, started, completed = (f"{YESTERDAY}T{clock}:00Z" for clock in times.split())
    return {"id": job_id, "labels": list(labels), "conclusion": "success", "steps": [], "status": "completed",
            "created_at": created, "started_at": started, "completed_at": completed}


PEAK_JOBS = [
    timed_job(1, "10:00 10:00 10:30"),
    timed_job(2, "10:00 10:00 10:20"),
    timed_job(3, "10:00 10:10 10:40"),
    timed_job(4, "10:05 10:20 10:50"),
    timed_job(5, "10:25 10:30 10:35"),
    timed_job(6, "10:55 11:00 11:10"),
    timed_job(7, "10:00 10:00 11:00", ("ubuntu-latest",)),
]


class WindowTest(unittest.TestCase):
    def test_window_is_seven_utc_days_ending_today(self):
        self.assertEqual(DAYS, [f"2026-12-{day}" for day in range(13, 20)])

    def test_parse_time_accepts_iso_and_unix_seconds(self):
        self.assertEqual(okr_rules.parse_time("2026-12-18T10:00:00Z"), datetime(2026, 12, 18, 10, tzinfo=timezone.utc))
        self.assertEqual(okr_rules.parse_time(0), datetime(1970, 1, 1, tzinfo=timezone.utc))
        self.assertIsNone(okr_rules.parse_time("yesterday"))
        self.assertIsNone(okr_rules.parse_time(True))


class PeakQueueTest(unittest.TestCase):
    def test_p90_wait_counts_only_jobs_queued_while_every_runner_slot_was_busy(self):
        rows = by(okr_rules.peak_queue_rows(PEAK_JOBS, LABEL, 2, NOW, DAYS), okr_rules.PEAK_QUEUE_P90)
        self.assertEqual(len(rows), 7)
        day = rows[YESTERDAY]
        self.assertEqual((day["value"], day["detail"]["jobs"], day["detail"]["peak_minutes"]), (840.0, 3, 25.0))
        self.assertEqual(day["detail"]["max_runners"], 2)
        self.assertIsNone(rows["2026-12-19"]["value"])


class PickupTest(unittest.TestCase):
    def test_daily_p50_and_p90_of_runner_label_pickup_by_day_started(self):
        never = {"id": 8, "labels": [LABEL], "status": "completed", "created_at": f"{YESTERDAY}T09:00:00Z"}
        rows = okr_rules.pickup_rows(PEAK_JOBS + [never], LABEL, DAYS)
        p50, p90 = by(rows, okr_rules.PICKUP_P50)[YESTERDAY], by(rows, okr_rules.PICKUP_P90)[YESTERDAY]
        self.assertEqual(p50["detail"]["jobs"], 6)
        self.assertEqual(p50["value"], 300.0)
        self.assertEqual(p90["value"], 750.0)
        self.assertEqual(by(rows, okr_rules.PICKUP_P50)["2026-12-19"]["detail"]["never_started_in_window"], 1)


SETUP_OK = [{"name": "Set up job", "conclusion": "success"}, {"name": "Run tests", "conclusion": "failure"}]
SETUP_FAILED = [{"name": "Set up job", "conclusion": "failure"}]
LOST = "The self-hosted runner: r-3 lost communication with the server. Verify the machine is running."


def outcome_job(job_id, day, conclusion, steps, labels=("self-hosted", LABEL)):
    return {"id": job_id, "labels": list(labels), "conclusion": conclusion, "steps": steps,
            "created_at": f"{day}T10:00:00Z", "started_at": f"{day}T10:00:30Z", "completed_at": f"{day}T10:05:00Z"}


class RunnerSuccessTest(unittest.TestCase):
    def test_rate_per_day_counts_only_lost_runner_and_setup_failures(self):
        jobs = [
            outcome_job(1, "2026-12-16", "success", SETUP_OK[:1]),
            outcome_job(2, "2026-12-16", "success", SETUP_OK[:1]),
            outcome_job(3, "2026-12-16", "failure", SETUP_FAILED),
            outcome_job(4, "2026-12-16", "failure", SETUP_OK),
            outcome_job(5, "2026-12-16", "failure", SETUP_OK, ("ubuntu-latest",)),
            outcome_job(6, "2026-12-17", "success", SETUP_OK[:1]),
            outcome_job(7, "2026-12-17", "failure", SETUP_OK),
            outcome_job(8, "2026-12-17", "cancelled", SETUP_OK),
            outcome_job(9, "2026-12-17", "failure", SETUP_OK),
        ]
        annotations = {7: [LOST], 8: [], 9: None, 3: [], 4: []}
        rows = by(okr_rules.runner_success_rows(jobs, annotations, LABEL, DAYS), okr_rules.RUNNER_SUCCESS)
        first, second = rows["2026-12-16"], rows["2026-12-17"]
        self.assertEqual(first["value"], 66.7)
        self.assertEqual({key: first["detail"][key] for key in ("succeeded", "runner_failures", "code_failures_excluded",
                                                                "code_failures_unchecked")}, {
            "succeeded": 2, "runner_failures": 1, "code_failures_excluded": 1, "code_failures_unchecked": 0})
        self.assertEqual(second["value"], 50.0)
        self.assertEqual((second["detail"]["runner_failures"], second["detail"]["code_failures_unchecked"]), (1, 1))
        self.assertIn("GitHub loses the runner", first["detail"]["rule"])
        self.assertIsNone(rows["2026-12-19"]["value"])


class MinutesShareTest(unittest.TestCase):
    def test_share_of_minutes_on_the_runner_label_by_day_finished(self):
        hosted = timed_job(10, "10:00 10:00 10:30", ("ubuntu-latest",))
        other = timed_job(11, "10:00 10:00 10:10", ("self-hosted", "other"))
        mine = timed_job(12, "10:00 10:00 11:00")
        row = by(okr_rules.minutes_share_rows([hosted, other, mine], LABEL, DAYS), okr_rules.MINUTES_SHARE)[YESTERDAY]
        self.assertEqual(row["value"], 60.0)
        self.assertEqual((row["detail"]["runner_label_minutes"], row["detail"]["github_hosted_minutes"],
                          row["detail"]["other_self_hosted_minutes"]), (60.0, 30.0, 10.0))


def pr_run(back, pr, sha, times, conclusion="success"):
    day = (NOW.date() - timedelta(days=back)).isoformat()
    start, end = times.split("-")
    return ("o/r", {"event": "pull_request" if pr else "push", "head_sha": sha, "head_branch": f"b{pr}",
                    "pull_requests": [{"number": pr}] if pr else [], "status": "completed", "conclusion": conclusion,
                    "created_at": f"{day}T{start}:00Z", "updated_at": f"{day}T{end}:00Z"})


class CiPerPrTest(unittest.TestCase):
    def test_push_to_green_median_and_p90_per_day(self):
        runs = [
            pr_run(0, 1, "a", "10:00-10:05", "failure"),
            pr_run(0, 1, "b", "10:20-10:30"), pr_run(0, 1, "b", "10:20-10:40"),
            pr_run(0, 1, "c", "10:50-10:55"),
            pr_run(0, 2, "d", "11:00-11:10"),
            pr_run(0, 3, "e", "12:00-12:30", "failure"),
            pr_run(0, None, "f", "09:00-09:50"),
            pr_run(1, 4, "g", "08:00-08:30", "skipped"),
        ]
        rows = okr_rules.ci_per_pr_rows(runs, DAYS)
        median, p90 = by(rows, okr_rules.CI_PER_PR_MEDIAN), by(rows, okr_rules.CI_PER_PR_P90)
        self.assertEqual([median[day]["detail"]["prs"] for day in DAYS], [0, 0, 0, 0, 0, 1, 2])
        self.assertEqual((median["2026-12-19"]["value"], p90["2026-12-19"]["value"]), (25.0, 37.0))
        self.assertEqual((median[YESTERDAY]["value"], p90[YESTERDAY]["value"]), (30.0, 30.0))
        self.assertEqual(len(rows), 14)


def epoch(day, hour):
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00").timestamp()


class CompletionTest(unittest.TestCase):
    def test_daily_clean_agent_completion_rate(self):
        today, two_days_ago = "2026-12-19", "2026-12-17"
        tasks = [
            {"id": 1, "status": "done", "completed_at": epoch(today, 10)},
            {"id": 2, "status": "done", "completed_at": epoch(today, 10)},
            {"id": 3, "status": "done", "completed_at": epoch(today, 10)},
            {"id": 4, "status": "done", "completed_at": epoch(two_days_ago, 10)},
            {"id": 5, "status": "done", "completed_at": epoch(today, 11)},
            {"id": 6, "status": "ready", "completed_at": None},
        ]
        events = [
            {"task_id": 1, "kind": "claim", "actor": "agent", "created_at": epoch(today, 9)},
            {"task_id": 2, "kind": "claim", "actor": "agent", "created_at": epoch(today, 8)},
            {"task_id": 2, "kind": "claim_resumed", "actor": "agent", "created_at": epoch(today, 9)},
            {"task_id": 3, "kind": "claim", "actor": "agent", "created_at": epoch(today, 9)},
            {"task_id": 3, "kind": "updated", "actor": "human", "created_at": epoch(today, 12)},
            {"task_id": 4, "kind": "claim", "actor": "agent", "created_at": epoch(two_days_ago, 9)},
            {"task_id": 4, "kind": "updated", "actor": "human", "created_at": epoch(today, 12)},
            {"task_id": 5, "kind": "updated", "actor": "human", "created_at": epoch(today, 11)},
        ]
        rows = by(okr_rules.completion_rows(tasks, events, "human", NOW, okr_rules.window_days(NOW, 3)),
                  okr_rules.AGENT_COMPLETION)
        latest, settled = rows[today], rows[two_days_ago]
        self.assertEqual({key: latest["detail"][key] for key in ("done", "clean", "retried", "manually_fixed",
                                                                 "not_agent")},
                         {"done": 3, "clean": 1, "retried": 1, "manually_fixed": 1, "not_agent": 1})
        self.assertEqual((latest["value"], latest["detail"]["provisional"]), (33.3, True))
        self.assertEqual((settled["detail"]["done"], settled["value"], settled["detail"]["provisional"]),
                         (1, 100.0, False))
        self.assertIn("Manual fix", latest["detail"]["rule"])


class AuthCoverageTest(unittest.TestCase):
    def test_share_of_authenticated_requests_per_day(self):
        counters = [{"id": YESTERDAY, "day": YESTERDAY, "authenticated": 30, "unauthenticated": 10}]
        rows = by(okr_rules.auth_coverage_rows(counters, DAYS), okr_rules.AUTH_COVERAGE)
        self.assertEqual(rows[YESTERDAY]["value"], 75.0)
        self.assertIsNone(rows["2026-12-19"]["value"])


class RecoveryTest(unittest.TestCase):
    def test_daily_mean_of_recovered_restarts(self):
        restarts = [
            {"service": "controller", "started_at": f"{YESTERDAY}T10:00:00+00:00", "ready_at": f"{YESTERDAY}T10:01:00+00:00"},
            {"service": "runner-1", "started_at": f"{YESTERDAY}T11:00:00+00:00", "ready_at": f"{YESTERDAY}T11:03:00+00:00"},
            {"service": "runner-2", "started_at": f"{YESTERDAY}T12:00:00+00:00", "ready_at": None},
        ]
        row = by(okr_rules.recovery_rows(restarts, DAYS), okr_rules.RECOVERY_MEAN)[YESTERDAY]
        self.assertEqual(row["value"], 120.0)
        self.assertEqual((row["detail"]["recovered"], row["detail"]["not_recovered"]), (2, 1))
        self.assertEqual(row["detail"]["services"], ["controller", "runner-1", "runner-2"])


if __name__ == "__main__":
    unittest.main()
