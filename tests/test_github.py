"""The GitHub client pages through results and never puts its token in an error."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from boardroom.github import GitHubClient, GitHubError, repos_from_environment

TOKEN = "test-token-not-real-123"


class FakeApi(BaseHTTPRequestHandler):
    seen_auth: list[str] = []

    def do_GET(self):
        FakeApi.seen_auth.append(self.headers.get("Authorization", ""))
        port = self.server.server_address[1]
        if self.path.startswith("/repos/o/r/actions/runs?"):
            page = 2 if "page=2" in self.path else 1
            body = {"workflow_runs": [{"id": page}]}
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


if __name__ == "__main__":
    unittest.main()
