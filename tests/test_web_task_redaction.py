"""Web task surfaces redact result/error text before display; storage stays raw (#70)."""

import json
import re
import unittest
from unittest import mock

from fastapi.encoders import jsonable_encoder

import test_reviews_snapshot as _review_fixture
from test_web_live_task_view import NOISY_OUTPUT, SECRETS
from virtuoso.configuration import Settings
from virtuoso.core.models import ExecutionResult
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.storage.task_store import TaskStore
from web_legacy_fixture import legacy_create_app as create_app

TASK_FIELDS = ("result", "error", "last_error_message", "last_error")
# Secret-free and longer than 200 characters, with markup that must stay escaped.
CLEAN_OUTPUT = (
    "<script>alert(1)</script>\nagent finished\ninput_tokens=1234\n"
    + "".join(f"step {index:02d}: ok\n" for index in range(20))
)
assert len(CLEAN_OUTPUT) >= 200
FAILED_LOG = (
    r"\AWARNING:virtuoso\.core\.task_redaction:"
    r"Task text redaction failed; value withheld \(length=\d+\)\Z"
)


def _section(body, section_id):
    match = re.search(rf'<section id="{section_id}">(.*?)</section>', body, re.DOTALL)
    assert match, section_id
    return match.group(1)


class WebTaskRedactionTests(unittest.TestCase):
    setUp = _review_fixture.ReviewSnapshotTests.setUp
    tearDown = _review_fixture.ReviewSnapshotTests.tearDown

    def client(self):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
        )
        from fastapi.testclient import TestClient

        return TestClient(create_app(settings=settings, service=self.service))

    def run_task(self, *, stdout=None, stderr=None):
        original = self.adapter.execute
        success = stderr is None

        def execute(task_path, project_path, *, control=None, execution_path=None):
            result = original(
                task_path, project_path, control=control, execution_path=execution_path
            )
            return ExecutionResult(
                success, result.agent, 0 if success else 1,
                stdout=stdout or "", stderr=stderr or "",
            )

        self.adapter.execute = execute
        try:
            submission = self.service.submit_task("change", project_name="demo")
            self.service.execute_task("demo", submission.task_id)
        finally:
            self.adapter.execute = original
        return submission.task_id

    def stored(self, task_id):
        return TaskStore(self.project).get_task(task_id).state

    def blocked_task(self, error):
        task_id = self.service.submit_task("waiting", project_name="demo").task_id
        TaskStore(self.project).mark_blocked(task_id, error=error)
        return task_id

    def observability(self, task_id):
        return self.service.get_task_observability(
            "demo", task_id, principal=self.principal
        )

    def assert_no_secrets(self, text):
        for secret in SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, text)

    # --- R: red before the fix -------------------------------------------------

    def test_task_json_result_redacted(self):  # R1
        task_id = self.run_task(stdout=NOISY_OUTPUT)
        self.assertIn(SECRETS[0], self.stored(task_id).result)
        payload = self.client().get(f"/tasks/demo/{task_id}").json()
        self.assertEqual(payload["status"], "succeeded")
        self.assert_no_secrets(payload["result"])
        self.assertIn("ANTHROPIC_API_KEY=[REDACTED]", payload["result"])

    def test_task_json_error_fields_redacted(self):  # R2
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        state = self.stored(task_id)
        self.assertIn(SECRETS[0], state.error)
        self.assertIn(SECRETS[0], state.last_error_message)
        payload = self.client().get(f"/tasks/demo/{task_id}").json()
        for field in ("error", "last_error_message", "last_error"):
            with self.subTest(field=field):
                self.assertTrue(payload[field])
                self.assert_no_secrets(payload[field])
                self.assertIn("[REDACTED]", payload[field])

    def test_task_list_redacted(self):  # R3
        succeeded = self.run_task(stdout=NOISY_OUTPUT)
        failed = self.run_task(stderr=NOISY_OUTPUT)
        tasks = {
            item["id"]: item
            for item in self.client().get("/tasks", params={"project": "demo"}).json()["tasks"]
        }
        for task_id in (succeeded, failed):
            with self.subTest(task_id=task_id):
                self.assert_no_secrets(
                    json.dumps({key: tasks[task_id][key] for key in TASK_FIELDS})
                )

    def test_dashboard_last_error_redacted(self):  # R4
        self.run_task(stderr=NOISY_OUTPUT)
        self.assert_no_secrets(self.client().get("/").text)

    def test_live_last_error_redacted(self):  # R5 (Last error)
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        body = self.client().get(f"/tasks/demo/{task_id}/live").text
        cell = re.search(r"<th>Last error</th><td>(.*?)</td>", body, re.DOTALL)
        assert cell
        self.assertIn("[REDACTED]", cell.group(1))
        self.assert_no_secrets(_section(body, "live-run"))

    def test_redaction_failure_fails_closed(self):  # R7
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        stored = self.stored(task_id)
        with mock.patch.object(
            ConservativeContextRedactor, "redact_text",
            side_effect=RuntimeError(f"boom {NOISY_OUTPUT}"),
        ), self.assertLogs("virtuoso.core.task_redaction", "WARNING") as logs:
            response = self.client().get(f"/tasks/demo/{task_id}")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        for field in ("error", "last_error_message", "last_error"):
            with self.subTest(field=field):
                self.assertEqual(payload[field], "[REDACTED: redaction failed]")
        self.assert_no_secrets(response.text)
        self.assertEqual(len(logs.output), 3)
        lengths = {len(stored.error), len(stored.last_error_message)}
        for line in logs.output:
            with self.subTest(line=line):
                self.assertRegex(line, FAILED_LOG)
                self.assertIn(int(re.search(r"length=(\d+)", line).group(1)), lengths)
                self.assert_no_secrets(line)
                for fragment in ("agent finished", "input_tokens", "boom", "script"):
                    self.assertNotIn(fragment, line)

    # --- G: green before and after the fix -----------------------------------

    def test_non_secret_fields_byte_identical(self):  # G1
        succeeded = self.run_task(stdout=CLEAN_OUTPUT)
        failed = self.run_task(stderr=CLEAN_OUTPUT)
        client = self.client()
        listed = {
            item["id"]: item
            for item in client.get("/tasks", params={"project": "demo"}).json()["tasks"]
        }
        for task_id in (succeeded, failed):
            state = self.stored(task_id)
            expected = {
                "result": state.result,
                "error": state.error,
                "last_error_message": state.last_error_message,
                "last_error": state.last_error_message or state.error,
            }
            self.assertTrue(any(value and len(value) >= 200 for value in expected.values()))
            detail = client.get(f"/tasks/demo/{task_id}").json()
            for field, value in expected.items():
                with self.subTest(task_id=task_id, field=field):
                    self.assertEqual(detail[field], value)
                    self.assertEqual(listed[task_id][field], value)
        dashboard = client.get("/").text
        live = client.get(f"/tasks/demo/{failed}/live").text
        for name, body in (("dashboard", dashboard), ("live", live)):
            with self.subTest(page=name):
                self.assertNotIn("<script>alert(1)</script>", body)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)

    def test_none_and_empty_preserved(self):  # G2
        succeeded = self.run_task(stdout=CLEAN_OUTPUT)
        failed = self.run_task(stderr=CLEAN_OUTPUT)
        client = self.client()
        self.assertIsNone(self.stored(succeeded).error)
        self.assertIsNone(client.get(f"/tasks/demo/{succeeded}").json()["error"])
        self.assertIsNone(self.stored(failed).result)
        self.assertIsNone(client.get(f"/tasks/demo/{failed}").json()["result"])

    def test_other_payload_keys_unchanged(self):  # G3
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        payload = self.client().get(f"/tasks/demo/{task_id}").json()
        expected = jsonable_encoder(self.service.get_task("demo", task_id).to_dict())
        for key, value in expected.items():
            if key in TASK_FIELDS:
                continue
            with self.subTest(key=key):
                self.assertEqual(payload[key], value)

    def test_storage_not_mutated(self):  # G4
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        client = self.client()
        client.get(f"/tasks/demo/{task_id}")
        client.get("/tasks", params={"project": "demo"})
        client.get(f"/tasks/demo/{task_id}/live")
        client.get(f"/tasks/demo/{task_id}/observability")
        state = self.stored(task_id)
        for value in (state.error, state.last_error_message):
            for secret in SECRETS:
                with self.subTest(secret=secret):
                    self.assertIn(secret, value)
        on_disk = TaskStore(self.project).get_task(task_id).state_path.read_text()
        self.assertIn(SECRETS[0], on_disk)


if __name__ == "__main__":
    unittest.main()
