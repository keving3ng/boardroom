"""CI time per PR over many collector runs: each PR counts once and older days keep their value (BOARDROOM-22)."""

import threading
import unittest
from datetime import datetime, timezone

from boardroom import collectors, github, okr_rules
from test_collectors import LABEL, open_db


def at(text):
    return datetime.strptime(f"2026-{text}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


def stamp(text):
    return at(text).strftime("%Y-%m-%dT%H:%M:%SZ")


class TimedGitHub:
    """Shows the runs as GitHub would at `now`: only the asked days, and PR numbers only while the PR is open."""

    def __init__(self, can_read_pulls):
        self.can_read_pulls = can_read_pulls
        self.now, self._runs, self._pulls, self.pull_calls = None, [], [], []

    def pull(self, number, branch, created, closed=None):
        self._pulls.append({"number": number, "branch": branch, "created": created, "closed": closed})

    def run(self, run_id, branch, sha, created, done, conclusion="success", listed=True, owner="o"):
        self._runs.append({"id": run_id, "branch": branch, "sha": sha, "created": created, "done": done,
                           "conclusion": conclusion, "listed": listed, "owner": owner})

    def runs(self, repo, since_day):
        found = []
        for run in self._runs:
            if at(run["created"]) > self.now or stamp(run["created"])[:10] < since_day:
                continue
            finished = at(run["done"]) <= self.now
            numbers = [pull["number"] for pull in self._pulls if run["listed"] and pull["branch"] == run["branch"]
                       and at(pull["created"]) <= self.now and not (pull["closed"] and at(pull["closed"]) <= self.now)]
            found.append({"id": run["id"], "event": "pull_request", "head_sha": run["sha"], "head_branch": run["branch"],
                          "head_repository": {"owner": {"login": run["owner"]}} if run["owner"] else None,
                          "pull_requests": [{"number": number} for number in numbers],
                          "status": "completed" if finished else "in_progress",
                          "conclusion": run["conclusion"] if finished else None,
                          "created_at": stamp(run["created"]),
                          "updated_at": stamp(run["done"] if finished else run["created"])})
        return found

    def pulls(self, repo, head):
        self.pull_calls.append(head)
        if not self.can_read_pulls:
            return None
        return [{"number": pull["number"], "created_at": stamp(pull["created"])} for pull in self._pulls
                if f"o:{pull['branch']}" == head and at(pull["created"]) <= self.now]

    def jobs(self, repo, run_id):
        return []


class CiTimeCase(unittest.TestCase):
    can_read_pulls = True

    def setUp(self):
        self.db = open_db()
        self.github = TimedGitHub(self.can_read_pulls)
        self.job = collectors.github_job(self.github, ["o/r"], LABEL, 16, 3600)

    def collect(self, *moments):
        for moment in moments:
            self.github.now = at(moment)
            result = collectors.run_job(self.db, threading.Lock(), self.job, lambda: self.github.now)
            self.assertEqual(result["status"], "ok", result)

    def counted(self):
        return {row["day"][5:]: row["detail"]["prs"]
                for row in collectors.list_metric_values(self.db, okr_rules.CI_PER_PR_MEDIAN) if row["detail"]["prs"]}

    def minutes(self, day):
        return {row["day"][5:]: row["value"]
                for row in collectors.list_metric_values(self.db, okr_rules.CI_PER_PR_MEDIAN)}[day]


class OncePerPrTest(CiTimeCase):
    def test_a_partly_collected_day_is_completed_after_a_gap(self):
        self.github.pull(1, "one", "12-10 08:00")
        self.github.pull(2, "two", "12-10 15:50")
        self.github.run(1, "one", "a", "12-10 08:00", "12-10 08:10")
        self.github.run(2, "two", "b", "12-10 15:50", "12-10 16:00")
        self.collect("12-10 09:00")
        self.assertEqual(self.counted(), {"12-10": 1})
        self.collect("12-12 09:00")
        self.assertEqual(self.counted(), {"12-10": 2})

    def test_another_run_on_the_green_head_next_day_counts_the_pr_once(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "one", "a", "12-11 09:00", "12-11 09:05")
        self.collect("12-10 18:00", "12-11 18:00")
        self.assertEqual(self.counted(), {"12-10": 1})
        self.assertEqual(self.minutes("12-10"), 10.0)

    def test_a_failed_run_on_the_green_head_next_day_does_not_take_the_pr_away(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "one", "a", "12-11 09:00", "12-11 09:05", "failure")
        self.collect("12-10 18:00", "12-11 18:00")
        self.assertEqual(self.counted(), {"12-10": 1})

    def test_a_reused_branch_without_pr_numbers_counts_the_second_pr(self):
        self.github.pull(1, "dev", "12-01 10:00", "12-01 11:00")
        self.github.pull(2, "dev", "12-20 10:00", "12-20 11:00")
        self.github.run(1, "dev", "a", "12-01 10:00", "12-01 10:10", listed=False)
        self.github.run(2, "dev", "b", "12-20 10:00", "12-20 10:20", listed=False)
        self.collect("12-01 18:00", "12-20 18:00")
        self.assertEqual(self.counted(), {"12-01": 1, "12-20": 1})
        self.assertEqual(self.minutes("12-20"), 20.0)

    def test_a_pr_pushed_again_is_not_counted_again_after_merge(self):
        self.github.pull(3, "three", "12-07 10:00", "12-15 19:00")
        self.github.run(1, "three", "a", "12-07 10:00", "12-07 10:10")
        self.github.run(2, "three", "b", "12-15 17:00", "12-15 17:10")
        self.collect("12-07 18:00")
        self.assertEqual(self.counted(), {"12-07": 1})
        self.collect("12-15 18:00")
        self.assertEqual(self.counted(), {"12-07": 1})
        self.collect("12-15 20:00")
        self.assertEqual(self.counted(), {"12-07": 1})

    def test_a_settled_day_keeps_its_value_when_a_later_run_sees_less_history(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10", "failure")
        self.github.run(2, "one", "b", "12-12 10:00", "12-12 10:10")
        self.collect("12-12 18:00")
        settled = self.minutes("12-12")
        self.assertEqual(settled, 2 * 24 * 60 + 10)
        for day in range(13, 21):
            self.collect(f"12-{day} 18:00")
            self.assertEqual(self.minutes("12-12"), settled, day)
        self.assertEqual(self.counted(), {"12-12": 1})

    def test_rerunning_a_green_run_later_does_not_move_the_pr(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10")
        self.collect("12-10 18:00")
        self.github._runs[0]["done"] = "12-17 09:00"
        self.collect("12-17 08:00", "12-17 18:00")
        self.assertEqual(self.counted(), {"12-10": 1})

    def test_a_failed_run_that_passes_when_rerun_counts_then(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10", "failure")
        self.collect("12-10 18:00")
        self.assertEqual(self.counted(), {})
        self.github._runs[0].update(done="12-12 09:00", conclusion="success")
        self.collect("12-12 18:00")
        self.assertEqual(self.counted(), {"12-12": 1})

    def test_a_day_changed_by_a_run_seen_a_week_later_is_restated(self):
        self.github.pull(1, "one", "12-10 10:00")
        self.github.run(1, "one", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "one", "a", "12-10 13:00", "12-17 09:00")
        self.collect("12-10 12:00", "12-17 18:00")
        self.assertEqual(self.counted(), {"12-17": 1})

    def test_a_day_settled_before_runs_were_stored_is_kept(self):
        row = {"day": "2026-12-14", "metric": okr_rules.CI_PER_PR_MEDIAN, "value": 99.0, "detail": {"prs": 4}}
        partial = {**row, "day": "2026-12-15"}
        collectors.write_rows(self.db, collectors.GITHUB_ACTIONS, [row, partial], at("12-15 09:00"))
        self.github.pull(1, "one", "12-14 10:00")
        self.github.run(1, "one", "a", "12-14 10:00", "12-14 10:10")
        self.collect("12-15 18:00", "12-16 18:00")
        self.assertEqual(self.minutes("12-14"), 99.0)
        self.assertEqual(self.counted(), {"12-14": 4})


class WithoutPullsAccessTest(OncePerPrTest):
    """The same promises when the token may not list pull requests."""

    can_read_pulls = False


class PrIdentityTest(CiTimeCase):
    def test_a_pr_first_seen_after_merge_is_found_by_branch_and_time(self):
        self.github.pull(3, "dev", "12-05 10:00", "12-15 17:30")
        self.github.pull(4, "dev", "12-16 09:00", "12-16 10:00")
        self.github.run(1, "dev", "a", "12-05 10:00", "12-05 10:10")
        self.github.run(2, "dev", "b", "12-15 17:00", "12-15 17:10")
        self.github.run(3, "dev", "c", "12-16 09:00", "12-16 09:10")
        self.collect("12-05 18:00", "12-15 18:00", "12-16 18:00")
        self.assertEqual(self.counted(), {"12-05": 1, "12-16": 1})

    def test_a_branch_reused_while_its_new_pr_is_open_does_not_claim_the_old_run(self):
        self.github.pull(3, "dev", "12-10 10:00", "12-10 10:30")
        self.github.pull(4, "dev", "12-11 10:00")
        self.github.run(1, "dev", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "dev", "b", "12-11 10:00", "12-11 10:10")
        self.collect("12-11 18:00")
        self.assertEqual(self.counted(), {"12-10": 1, "12-11": 1})

    def test_only_runs_without_a_stored_number_are_looked_up(self):
        self.github.pull(3, "dev", "12-10 10:00")
        self.github.run(1, "dev", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "dev", "a", "12-10 10:00", "12-10 10:10")
        self.collect("12-10 18:00", "12-10 19:00")
        self.assertEqual(self.github.pull_calls, ["o:dev"])

    def test_a_deleted_fork_is_not_mistaken_for_a_branch_of_the_repo(self):
        self.github.pull(3, "main", "12-10 09:00")
        self.github.run(1, "main", "a", "12-10 10:00", "12-10 10:10")
        self.github.run(2, "main", "b", "12-10 11:00", "12-10 11:10", listed=False, owner=None)
        self.collect("12-10 18:00")
        self.assertEqual(self.counted(), {"12-10": 2})


class PullsRequestTest(unittest.TestCase):
    def test_closed_prs_are_asked_for_and_a_refusal_is_not_an_error(self):
        client, urls = github.GitHubClient("t"), []
        client._get = lambda url: (urls.append(url), ([{"number": 3}], None))[1]
        self.assertEqual(client.pulls("o/r", "o:dev"), [{"number": 3}])
        self.assertEqual(urls, ["https://api.github.com/repos/o/r/pulls?head=o%3Adev&state=all&per_page=100"])

        def refuse(url):
            raise github.GitHubError("HTTP 403")
        client._get = refuse
        self.assertIsNone(client.pulls("o/r", "o:dev"))


if __name__ == "__main__":
    unittest.main()
