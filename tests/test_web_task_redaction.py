"""Web task surfaces redact result/error text before display; storage stays raw (#70)."""

import json
import re
import unittest
from unittest import mock

from fastapi.encoders import jsonable_encoder

import test_reviews_snapshot as _review_fixture
from test_web_live_task_view import NOISY_OUTPUT, SECRETS
from virtuoso.configuration import Settings
from virtuoso.core.models import ExecutionResult, WorkspaceStatus
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.workspace_store import WorkspaceStore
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

    def test_live_events_redacted(self):  # R5 (events)
        task_id = self.run_task(stderr=NOISY_OUTPUT)
        workspace = self.service.get_task("demo", task_id).workspaces[0]
        WorkspaceStore(self.project).update(
            task_id, workspace.workspace_id,
            status=WorkspaceStatus.INVALID, last_error=NOISY_OUTPUT,
        )
        body = self.client().get(f"/tasks/demo/{task_id}/live").text
        events = _section(body, "live-events")
        self.assertIn("Current task state", events)
        self.assertIn("Workspace generation", events)
        self.assert_no_secrets(events)

    def test_observability_task_fields_redacted(self):  # R6
        failed = self.run_task(stderr=NOISY_OUTPUT)
        workspace = self.service.get_task("demo", failed).workspaces[0]
        WorkspaceStore(self.project).update(
            failed, workspace.workspace_id,
            status=WorkspaceStatus.INVALID, last_error=NOISY_OUTPUT,
        )
        view = self.observability(failed)
        items = view["timeline"]["items"]
        with self.subTest(part="decision_trace"):
            task = view["decision_trace"]["task"]
            self.assert_no_secrets(json.dumps({key: task.get(key) for key in TASK_FIELDS}))
            self.assertIn("[REDACTED]", task["error"])
        with self.subTest(part="timeline"):
            reasons = [x["reason"] for x in items if x["title"] == "Current task state"]
            self.assertEqual(len(reasons), 1)
            self.assert_no_secrets(reasons[0])
            self.assertIn("[REDACTED]", reasons[0])
        with self.subTest(part="workspace_timeline"):
            reasons = [x["reason"] for x in items if x["title"] == "Workspace generation"]
            self.assertEqual(len(reasons), 1)
            self.assert_no_secrets(reasons[0])
            self.assertIn("[REDACTED]", reasons[0])
        with self.subTest(part="blocker"):
            blocked = self.blocked_task(NOISY_OUTPUT)
            reason = self.observability(blocked)["blocker"]["reason"]
            self.assert_no_secrets(reason)
            self.assertIn("[REDACTED]", reason)
            page = self.client().get(f"/tasks/demo/{blocked}/observability").text
            timeline = page.split("<h2>Timeline</h2>", 1)[1].split("<h2>Usage</h2>", 1)[0]
            blocker = page.split("<h2>Why is this task blocked?</h2>", 1)[1].split("</section>", 1)[0]
            self.assert_no_secrets(timeline + blocker)
        with self.subTest(part="blocker_redacts_before_bound"):
            # Redaction shortens the secret, so text past the raw 500-char
            # bound must become visible; truncating first would drop it.
            raw = "password=" + "A" * 520 + "\nEND-OF-BLOCKER-MARKER"
            reason = self.observability(self.blocked_task(raw))["blocker"]["reason"]
            self.assertEqual(reason, "password=[REDACTED]\nEND-OF-BLOCKER-MARKER")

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

    def test_observability_non_task_fields_unchanged(self):  # G5
        failed = self.run_task(stderr=CLEAN_OUTPUT)
        workspace = self.service.get_task("demo", failed).workspaces[0]
        WorkspaceStore(self.project).update(
            failed, workspace.workspace_id,
            status=WorkspaceStatus.INVALID, last_error=CLEAN_OUTPUT,
        )
        state = self.stored(failed)
        view = self.observability(failed)
        self.assertEqual(view["decision_trace"]["task"], state.to_dict())
        reasons = {x["title"]: x["reason"] for x in view["timeline"]["items"]}
        self.assertEqual(reasons["Current task state"], state.last_error_message or state.error)
        self.assertEqual(reasons["Workspace generation"], CLEAN_OUTPUT)
        blocked = self.blocked_task(CLEAN_OUTPUT * 3)
        blocked_state = self.stored(blocked)
        raw = blocked_state.last_error_message or blocked_state.error
        self.assertEqual(self.observability(blocked)["blocker"]["reason"], str(raw)[:500])


if __name__ == "__main__":
    unittest.main()
