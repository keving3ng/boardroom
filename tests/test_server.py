import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

from boardroom import tokens
from boardroom.server import build_server


class ServerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.server = build_server(":memory:", 0)
        self.port = self.server.server_address[1]
        self.token = tokens.mint(self.server.connection, "chief-of-staff", [tokens.WRITE])["token"]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def get(self, path: str) -> tuple[int, Any]:
        return self.request(path)

    def post(self, path: str, body: Any) -> tuple[int, Any]:
        return self.request(path, json.dumps(body).encode("utf-8"))

    def request(self, path: str, data: bytes | None = None, token: str | None = "default") -> tuple[int, Any]:
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {self.token if token == 'default' else token}"
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())



class HealthRoutesTest(ServerCase):
    def test_healthz_is_ok_while_the_process_runs(self) -> None:
        self.assertEqual(self.get("/healthz"), (200, {"status": "ok"}))

    def test_readyz_is_ready_once_the_schema_is_in_place(self) -> None:
        self.assertEqual(self.get("/readyz"), (200, {"status": "ready"}))

    def test_unknown_path_is_not_found(self) -> None:
        self.assertEqual(self.get("/nope"), (404, {"error": "not_found"}))

    def test_decisions_can_be_created_and_listed(self) -> None:
        status, created = self.post("/decisions", {"title": "Keep SQLite", "decision": "Use SQLite", "decided_on": "2026-12-18"})
        self.assertEqual(status, 201)
        self.assertEqual(created["title"], "Keep SQLite")
        self.assertEqual(created["created_by"], "chief-of-staff")
        status, body = self.get("/decisions")
        self.assertEqual(status, 200)
        self.assertEqual([d["id"] for d in body["decisions"]], [created["id"]])

    def test_okrs_and_daily_values_can_be_created_and_listed(self) -> None:
        status, okr = self.post(
            "/okrs", {"objective": "Ship", "key_result": "Done per week", "target": 20, "target_date": "2027-03-31"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(self.get("/okrs")[1]["okrs"][0]["target"], 20.0)
        values_path = f"/okrs/{okr['id']}/values"
        self.assertEqual(self.post(values_path, {"day": "2026-12-18", "value": 7})[0], 200)
        self.assertEqual(self.post(values_path, {"day": "2026-12-18", "value": 8})[0], 200)
        self.assertEqual(self.get(values_path), (200, {"values": [{"day": "2026-12-18", "value": 8.0}]}))

    def test_bad_input_is_rejected(self) -> None:
        self.assertEqual(self.post("/decisions", {"title": "No decision"})[0], 400)
        self.assertEqual(self.request("/okrs", b"{not json")[0], 400)
        self.assertEqual(self.post("/okrs/42/values", {"day": "2026-12-18", "value": 1}), (404, {"error": "okr_not_found"}))
        self.assertEqual(self.get("/okrs/42/values"), (404, {"error": "okr_not_found"}))
        self.assertEqual(self.post("/nope", {})[0], 404)


class OversizedNumberTest(ServerCase):
    def test_numbers_too_large_to_store_are_refused_with_an_answer(self) -> None:
        okr = {"objective": "o", "key_result": "k", "target": 1, "target_date": "2026-12-31"}
        for digits in (400, 5000):
            with self.subTest(digits=digits):
                body = json.dumps(okr).replace(": 1,", f": 1{'0' * digits},").encode()
                self.assertEqual(self.request("/okrs", body)[0], 400)

    def test_a_body_nested_too_deeply_is_refused_with_an_answer(self) -> None:
        self.assertEqual(self.request("/decisions", b"[" * 60000)[0], 400)

    def test_whole_numbers_too_large_to_store_are_refused_with_an_answer(self) -> None:
        huge = 2**63
        ask = {"question": "q", "workbench_ask_id": "ASK-1", "workbench_ask_version": huge}
        self.assertEqual(self.post("/asks", ask)[0], 400)
        for field in ("reports", "recurrences", "reopens"):
            with self.subTest(field=field):
                finding = {"id": "AF-0123456789", "state": "open", "category": "c", field: huge}
                self.assertEqual(self.post("/process/audit-findings", {"findings": [finding]})[0], 400)
        largest = {"id": "AF-0123456789", "state": "open", "category": "c", "reports": huge - 1}
        self.assertEqual(self.post("/process/audit-findings", {"findings": [largest]})[0], 200)

    def test_ids_too_large_to_exist_are_not_found(self) -> None:
        huge = "9" * 30
        for path in (f"/okrs/{huge}/values", f"/asks/{huge}"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 404)
        self.assertEqual(self.post(f"/okrs/{huge}/values", {"day": "2026-12-19", "value": 1})[0], 404)


class TokenAuthTest(ServerCase):
    DECISION = {"title": "T", "decision": "D"}

    def post_as(self, token: str | None, path: str = "/decisions") -> tuple[int, Any]:
        return self.request(path, json.dumps(self.DECISION).encode("utf-8"), token=token)

    # Every data route, including those added after token auth, must refuse non-Boardroom tokens.
    GUARDED_GETS = (
        "/whoami", "/decisions", "/okrs", "/okrs/1/values", "/okr/data", "/sync/status", "/workbench/tasks",
        "/collectors/status", "/alerts?open=1", "/metrics", "/metrics/runner_success_rate", "/asks?status=open",
        "/asks/1", "/telegram/status", "/process/baselines",
    )
    GUARDED_POSTS = (
        "/decisions", "/okrs", "/okrs/1/values", "/asks", "/restarts", "/process/audit-findings", "/asks/1/resolve",
        "/model-settings", "/model-settings/undo",
    )

    def test_health_routes_need_no_token(self) -> None:
        self.assertEqual(self.request("/healthz", token=None)[0], 200)
        self.assertEqual(self.request("/readyz", token=None)[0], 200)

    def test_chief_of_staff_posts_with_its_own_boardroom_token(self) -> None:
        self.assertEqual(
            self.get("/whoami"), (200, {"participant": "chief-of-staff", "capabilities": [tokens.WRITE]})
        )
        status, created = self.post_as(self.token)
        self.assertEqual((status, created["created_by"]), (201, "chief-of-staff"))

    def test_tokens_not_minted_by_boardroom_are_refused_on_every_boardroom_route(self) -> None:
        foreign = ["wb_" + "x" * 43, "br_" + "x" * 43, self.token + "x", ""]
        for token in foreign + [None]:
            with self.subTest(token=token):
                self.assertEqual(self.post_as(token), (401, {"error": "unauthorized"}))
                for path in self.GUARDED_GETS:
                    self.assertEqual(self.request(path, token=token)[0], 401, path)
                for path in self.GUARDED_POSTS:
                    self.assertEqual(self.request(path, b"{}", token=token)[0], 401, path)
        self.assertEqual(self.get("/decisions")[1]["decisions"], [])

    def test_basic_or_unprefixed_schemes_are_refused(self) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/decisions", headers={"Authorization": f"Basic {self.token}"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request)
        self.assertEqual(caught.exception.code, 401)
        self.assertIn("Bearer", caught.exception.headers["WWW-Authenticate"])

    def test_revoked_token_is_refused(self) -> None:
        minted = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])
        self.assertEqual(self.post_as(minted["token"])[0], 201)
        tokens.revoke(self.server.connection, minted["id"])
        self.assertEqual(self.post_as(minted["token"])[0], 401)

    def test_writing_needs_the_write_capability(self) -> None:
        approver = tokens.mint(self.server.connection, "bullpen", [tokens.APPROVE])["token"]
        self.assertEqual(self.request("/decisions", token=approver)[0], 200)
        self.assertEqual(self.post_as(approver), (403, {"error": "needs boardroom_write"}))
        self.assertEqual(self.post_as(approver, "/okrs")[0], 403)
        self.assertEqual(self.post_as(approver, "/okrs/1/values")[0], 403)


if __name__ == "__main__":
    unittest.main()
