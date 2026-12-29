"""The GitHub client pages through results and never puts its token in an error."""

import json
import threading
import unittest
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from boardroom import collectors, github
from boardroom.github import GitHubClient, GitHubError, repos_from_environment
from test_collectors import LABEL, open_db

TOKEN = "test-token-not-real-123"


class FakeApi(BaseHTTPRequestHandler):
    seen_auth: list[str] = []

    def do_GET(self):
        FakeApi.seen_auth.append(self.headers.get("Authorization", ""))
        port = self.server.server_address[1]
        if self.path.startswith("/repos/o/r/actions/runs?"):
            page = 2 if "page=2" in self.path else 1
            body = {"total_count": 2, "workflow_runs": [{"id": page}]}
            self.send_response(200)
            if page == 1:
                self.send_header("Link", f'<http://127.0.0.1:{port}/repos/o/r/actions/runs?page=2>; rel="next"')
        elif self.path.startswith("/repos/o/r/check-runs/5/annotations"):
            body = [{"message": "lost communication with the server"}]
            self.send_response(200)
        else:
            body = {"message": "nope"}
            self.send_response(404)
        payload = json.dumps(body).encode()
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        return


class GitHubClientTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeApi)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = GitHubClient(TOKEN, f"http://127.0.0.1:{self.server.server_address[1]}")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_runs_follow_the_next_link_and_send_the_token(self):
        self.assertEqual([run["id"] for run in self.client.runs("o/r", "2026-12-12")], [1, 2])
        self.assertIn(f"Bearer {TOKEN}", FakeApi.seen_auth)

    def test_annotations_are_messages_or_none_when_unreadable(self):
        self.assertEqual(self.client.annotations("o/r", 5), ["lost communication with the server"])
        self.assertIsNone(self.client.annotations("o/r", 6))

    def test_errors_and_repr_never_hold_the_token(self):
        with self.assertRaises(GitHubError) as caught:
            self.client.jobs("o/r", 9)
        self.assertIn("HTTP 404", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(TOKEN, repr(self.client))

    def test_repos_must_be_owner_slash_name(self):
        self.assertEqual(repos_from_environment({"BOARDROOM_GITHUB_REPOS": "o/a,o/b"}), ["o/a", "o/b"])
        with self.assertRaises(ValueError):
            repos_from_environment({"BOARDROOM_GITHUB_REPOS": "../x"})


class BusyApi(BaseHTTPRequestHandler):
    """Lists runs as GitHub does: newest first, at most 1,000 per search, total_count capped at 2,500.

    Checked on microsoft/vscode, 2026-12-29: page 10 still links to page 11, which is empty with total_count 0.
    """

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        page, size = int(query.get("page", 1)), int(query["per_page"])
        if url.path.endswith("/jobs"):
            key, found = "jobs", self.server.jobs
        else:
            key, found = "workflow_runs", [run for run in self.server.runs if self.matches(run, query["created"])]
        total = min(len(found) + self.server.unlisted, 2500)
        beyond = page * size > 1000
        body = {"total_count": 0 if beyond else total, key: [] if beyond else found[(page - 1) * size:page * size]}
        payload = json.dumps(body).encode()
        self.send_response(200)
        if page * size < total and not beyond:
            following = urllib.parse.urlencode({**query, "page": page + 1})
            self.send_header("Link", f'<http://127.0.0.1:{self.server.server_address[1]}{url.path}?{following}>; rel="next"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    @staticmethod
    def matches(run, created):
        if created.startswith(">="):
            return run["created_at"] >= created[2:]
        first, last = created.split("..")
        return first <= run["created_at"] <= last

    def log_message(self, format, *args):
        return


class PartialListTest(unittest.TestCase):
    """A list GitHub cut short is completed or refused, never returned as if it were whole (BOARDROOM-27)."""

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BusyApi)
        self.server.runs, self.server.jobs, self.server.unlisted = [], [], 0
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.client = GitHubClient(TOKEN, f"http://127.0.0.1:{self.server.server_address[1]}")
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.since = (self.now - timedelta(days=7)).strftime("%Y-%m-%d")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def add_runs(self, count, apart):
        self.server.runs = [{"id": number, "created_at": (self.now - apart * number).strftime("%Y-%m-%dT%H:%M:%SZ")}
                            for number in range(count)]

    def collect(self):
        db = open_db()
        job = collectors.github_job(self.client, ["o/r"], LABEL, 16, 3600)
        collectors.register(db, [job], self.now)
        result = collectors.run_job(db, threading.Lock(), job, lambda: self.now)
        return result, db.execute("SELECT COUNT(*) FROM metric_values").fetchone()[0]

    def test_more_runs_than_one_search_returns_are_all_fetched_once(self):
        for count in (1000, 1001, 1500, 3200):
            with self.subTest(count=count):
                self.add_runs(count, timedelta(minutes=3))
                self.assertEqual(Counter(run["id"] for run in self.client.runs("o/r", self.since)), Counter(range(count)))

    def test_runs_that_cannot_be_split_further_fail_the_job_and_store_nothing(self):
        self.add_runs(1500, timedelta(0))
        result, stored = self.collect()
        self.assertEqual((result["status"], stored), ("failed", 0))
        self.assertIn("1500", result["error"])

    def test_fewer_runs_than_total_count_fail_the_job_and_store_nothing(self):
        self.add_runs(150, timedelta(minutes=3))
        self.server.unlisted = 1
        result, stored = self.collect()
        self.assertEqual((result["status"], stored), ("failed", 0))
        self.assertIn("150 of 151", result["error"])

    def test_the_page_cap_fails_the_job_and_stores_nothing(self):
        self.add_runs(201, timedelta(minutes=3))
        with mock.patch.object(github, "MAX_PAGES", 2):
            result, stored = self.collect()
        self.assertEqual((result["status"], stored), ("failed", 0))
        self.assertIn("2 pages", result["error"])

    def test_a_list_that_ends_on_the_last_allowed_page_is_whole(self):
        self.add_runs(200, timedelta(minutes=3))
        with mock.patch.object(github, "MAX_PAGES", 2):
            self.assertEqual(len(self.client.runs("o/r", self.since)), 200)

    def test_a_short_job_list_is_an_error(self):
        self.server.jobs, self.server.unlisted = [{"id": 1}], 1
        with self.assertRaises(GitHubError):
            self.client.jobs("o/r", 1)


if __name__ == "__main__":
    unittest.main()
