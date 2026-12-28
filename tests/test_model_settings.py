import hashlib
import http.client
import json
import re
import tempfile
import unittest
import urllib.request
from email.message import Message
from pathlib import Path
from unittest import mock

from boardroom import model_settings, store, tokens
from tests.test_server import ServerCase


class ModelSettingsTest(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = tokens.mint(self.server.connection, "kevin", [tokens.MODELS])["token"]
        self.agent = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])["token"]

    def change(self, body: dict[str, object], token: str, path: str = "/model-settings") -> tuple[int, dict]:
        return self.request(path, json.dumps(body).encode("utf-8"), token)

    def test_anyone_reads_but_agent_tokens_cannot_change(self) -> None:
        body = {"role": "leon", "model": "haiku", "base_revision": 0}
        self.assertEqual(self.request("/model-settings")[1]["models"]["leon"], "opus")
        self.assertEqual(self.change(body, "")[0], 401)
        self.assertEqual(self.change(body, self.agent)[0], 403)
        self.assertEqual(self.change({"base_revision": 0}, self.agent, "/model-settings/undo")[0], 403)
        self.assertEqual(self.get("/model-settings")[1]["revision"], 0)

    def test_the_key_matching_the_shipped_fingerprint_is_the_owner(self) -> None:
        key = "br_made-up-owner-key"
        with tempfile.TemporaryDirectory() as directory:
            fingerprint = Path(directory) / "owner_key.sha256"
            fingerprint.write_text(hashlib.sha256(key.encode()).hexdigest() + "\n")
            with mock.patch.object(tokens, "OWNER_KEY_FILE", fingerprint):
                body = {"role": "leon", "model": "haiku", "base_revision": 0}
                self.assertEqual(self.change(body, key)[0], 200)
                self.assertEqual(self.change(body, "br_another-key")[0], 401)

    def test_only_the_owner_can_be_given_the_capability(self) -> None:
        with self.assertRaises(store.InvalidInput):
            tokens.mint(self.server.connection, "bullpen", [tokens.MODELS])

    def test_change_is_recorded_and_undone_as_a_new_revision(self) -> None:
        status, changed = self.change({"role": "leon", "model": "sonnet", "base_revision": 0}, self.owner)
        self.assertEqual((status, changed["models"]["leon"], changed["revision"]), (200, "sonnet", 1))
        status, undone = self.change({"base_revision": 1}, self.owner, "/model-settings/undo")
        self.assertEqual((status, undone["models"]["leon"], undone["revision"]), (200, "opus", 2))
        self.assertEqual([(row["role"], row["changed_by"]) for row in undone["history"]],
                         [("undo", "kevin"), ("leon", "kevin")])

    def test_history_names_the_old_and_new_model_for_changes_and_undos(self) -> None:
        self.change({"role": "leon", "model": "sonnet", "base_revision": 0}, self.owner)
        self.change({"role": "triage", "model": "opus", "base_revision": 1}, self.owner)
        self.change({"base_revision": 2}, self.owner, "/model-settings/undo")
        settings = self.request("/model-settings", token=None)[1]
        self.assertEqual([row["changes"] for row in settings["history"]], [
            [{"role": "triage", "from": "opus", "to": "haiku"}],
            [{"role": "triage", "from": "haiku", "to": "opus"}],
            [{"role": "leon", "from": "opus", "to": "sonnet"}],
        ])
        self.assertEqual({role: last["revision"] for role, last in settings["last_changes"].items()},
                         {"leon": 1, "triage": 3})

    def test_a_role_keeps_its_last_change_after_it_leaves_the_history(self) -> None:
        self.change({"role": "leon", "model": "sonnet", "base_revision": 0}, self.owner)
        for revision in range(1, model_settings.HISTORY_LIMIT + 1):
            model = "opus" if revision % 2 else "haiku"
            self.change({"role": "triage", "model": model, "base_revision": revision}, self.owner)
        settings = self.get("/model-settings")[1]
        self.assertEqual(len(settings["history"]), model_settings.HISTORY_LIMIT)
        self.assertEqual(settings["last_changes"]["leon"]["revision"], 1)

    def test_refused_changes_alter_nothing(self) -> None:
        cases = [
            ({"role": "nobody", "model": "opus", "base_revision": 0}, 400),
            ({"role": "leon", "model": "fable", "base_revision": 0}, 400),
            ({"role": "chatgpt_implementer", "model": "opus", "base_revision": 0}, 400),
            ({"role": "leon", "model": "sonnet"}, 400),
            ({"role": "leon", "model": "sonnet", "base_revision": 7}, 409),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(self.change(body, self.owner)[0], expected)
        self.assertEqual(self.change({"base_revision": 0}, self.owner, "/model-settings/undo")[0], 409)
        self.assertEqual(self.get("/model-settings")[1]["revision"], 0)


class ModelsPageTest(ServerCase):
    def fetch(self, path: str) -> tuple[str, Message, str]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}") as response:
            return response.geturl(), response.headers, response.read().decode("utf-8")

    def test_the_page_and_its_assets_load_without_a_token_under_the_okr_policy(self) -> None:
        okr_policy = self.fetch("/okr")[1]["Content-Security-Policy"]
        for path, kind in (("/models", "text/html"), ("/models/app.js", "text/javascript"), ("/models/stats.js", "text/javascript"), ("/models/app.css", "text/css")):
            with self.subTest(path=path):
                _, headers, _ = self.fetch(path)
                self.assertTrue(headers["Content-Type"].startswith(kind))
                self.assertEqual(headers["Content-Security-Policy"], okr_policy)
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")

    def policy(self, path: str, hosts: list[str]) -> str:
        connection = http.client.HTTPConnection("127.0.0.1", self.port)
        self.addCleanup(connection.close)
        connection.putrequest("GET", path, skip_host=True)
        for host in hosts:
            connection.putheader("Host", host)
        connection.endheaders()
        return connection.getresponse().headers["Content-Security-Policy"]

    def test_only_the_models_page_may_connect_to_its_bullpen_sibling(self) -> None:
        plain = self.policy("/okr", ["boardroom.example.test"])
        cases = [
            ("boardroom.example.test", "bullpen.example.test"),
            ("BOARDROOM.Example.test:8443", "bullpen.example.test:8443"),
        ]
        for host, sibling in cases:
            with self.subTest(host=host):
                expected = plain.replace("connect-src 'self'", f"connect-src 'self' {sibling}")
                self.assertNotEqual(expected, plain)
                self.assertEqual(self.policy("/models", [host]), expected)
        for path in ("/okr", "/models/app.js", "/models/stats.js", "/models/app.css"):
            with self.subTest(path=path):
                self.assertEqual(self.policy(path, ["boardroom.example.test"]), plain)

    def test_a_host_that_is_not_a_plain_boardroom_name_adds_nothing_to_the_policy(self) -> None:
        plain = self.policy("/okr", ["boardroom.example.test"])
        cases = [
            [],
            ["boardroom.example.test", "boardroom.other.test"],
            ["example.test"],
            ["boardroom"],
            ["boardroom."],
            ["boardroom.*"],
            ["boardroom..test"],
            ["myboardroom.example.test"],
            ["boardroom.example.test; script-src *"],
            ["boardroom.example.test *"],
            ["boardroom.example.test, *"],
            ["boardroom.example.test/path"],
            ["boardroom.example.test:*"],
            ["boardroom.example.test:80@other.test"],
            ["boardroom.example.test\r\n X-Injected: 1"],
        ]
        for hosts in cases:
            with self.subTest(hosts=hosts):
                self.assertEqual(self.policy("/models", hosts), plain)

    def test_models_with_a_slash_redirects_to_the_page(self) -> None:
        self.assertTrue(self.fetch("/models/")[0].endswith("/models"))

    def test_the_page_names_every_role_and_model(self) -> None:
        script = self.fetch("/models/app.js")[2]
        for role, (_, models) in model_settings.ROLES.items():
            with self.subTest(role=role):
                self.assertIn(f'role: "{role}"', script)
                for model in models:
                    self.assertRegex(script, rf'(?m)^  "?{re.escape(model)}"?: "')


if __name__ == "__main__":
    unittest.main()
