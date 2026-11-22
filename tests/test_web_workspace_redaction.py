"""Web and observability surfaces redact WorkspaceState.last_error; storage stays raw (#75)."""

import json
from pathlib import Path
import unittest
from unittest import mock

import test_reviews_snapshot as _review_fixture
from test_task_redaction import ARCHITECTURE_NOTE, RaisingRedactor
from virtuoso.configuration import Settings
from virtuoso.core.models import ExecutionResult, WorkspaceStatus
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.core.task_redaction import TASK_REDACTION_FAILED, redact_task_fields
from virtuoso.storage.workspace_store import WorkspaceStore
from web_legacy_fixture import legacy_create_app as create_app

URL_SECRET = "ghp_FakeUrlSecretToken987654321"
BEARER_SECRET = "eyJhbGciOiJIUzI1NiJ9.FakeBearerPayload.FakeSig12345"
WORKSPACE_SECRETS = (URL_SECRET, BEARER_SECRET)
NOISY_WORKSPACE_ERROR = (
    f"fatal: unable to access 'https://ci-bot:{URL_SECRET}@github.com/org/repo.git/': "
    "The requested URL returned error: 403\n"
    f"Authorization: Bearer {BEARER_SECRET}\n"
    "<script>alert(1)</script>\n"
    "git worktree add failed"
)
CLEAN_WORKSPACE_ERROR = (
    "<script>alert(1)</script>\n"
    "git worktree add failed: branch already exists\n"
    "exit_code=128"
)
FAILED_LOG = (
    r"\AWARNING:virtuoso\.core\.task_redaction:"
    r"Task text redaction failed; value withheld \(length=\d+\)\Z"
)


class WebWorkspaceRedactionTests(unittest.TestCase):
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

    def create_workspace_with_error(self, last_error):
        original = self.adapter.execute

        def execute(task_path, project_path, *, control=None, execution_path=None):
            result = original(
                task_path, project_path, control=control, execution_path=execution_path
            )
            return ExecutionResult(True, result.agent, 0, stdout="ok", stderr="")

        self.adapter.execute = execute
        try:
            submission = self.service.submit_task("change", project_name="demo")
            self.service.execute_task("demo", submission.task_id)
        finally:
            self.adapter.execute = original
        task_id = submission.task_id
        workspace = self.service.get_task("demo", task_id).workspaces[0]
        WorkspaceStore(self.project).update(
            task_id,
            workspace.workspace_id,
            status=WorkspaceStatus.INVALID,
            last_error=last_error,
        )
        return task_id, workspace.workspace_id

    def observability(self, task_id):
        return self.service.get_task_observability(
            "demo", task_id, principal=self.principal
        )

    def assert_no_workspace_secrets(self, text):
        for secret in WORKSPACE_SECRETS:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, text)

    def assert_failed_redaction_logs(self, logs_output, expected_length):
        self.assertGreaterEqual(len(logs_output), 1)
        self.assertTrue(
            any(f"(length={expected_length})" in line for line in logs_output),
            logs_output,
        )
        for line in logs_output:
            with self.subTest(line=line):
                self.assertRegex(line, FAILED_LOG)
                self.assert_no_workspace_secrets(line)
                for fragment in ("git worktree add failed", "boom", "script", "ci-bot"):
                    self.assertNotIn(fragment, line)

    # --- R: red before the fix -----------------------------------------------

    def test_task_detail_workspace_last_error_redacted(self):  # R1
        task_id, _ = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        payload = self.client().get(f"/tasks/demo/{task_id}").json()
        for label, value in (
            ("workspace", payload["workspace"]["last_error"]),
            ("workspaces[0]", payload["workspaces"][0]["last_error"]),
        ):
            with self.subTest(field=label):
                self.assert_no_workspace_secrets(value)
                self.assertIn("https://[REDACTED]@github.com/org/repo.git/", value)
                self.assertIn("Authorization: Bearer [REDACTED]", value)
                self.assertIn("git worktree add failed", value)

    def test_task_list_workspace_last_error_redacted(self):  # R2
        task_id, _ = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        tasks = {
            item["id"]: item
            for item in self.client().get("/tasks", params={"project": "demo"}).json()["tasks"]
        }
        item = tasks[task_id]
        for label, value in (
            ("workspace", item["workspace"]["last_error"]),
            ("workspaces[0]", item["workspaces"][0]["last_error"]),
        ):
            with self.subTest(field=label):
                self.assert_no_workspace_secrets(value)
                self.assertIn("https://[REDACTED]@github.com/org/repo.git/", value)
                self.assertIn("Authorization: Bearer [REDACTED]", value)

    def test_task_payload_redaction_failure_fails_closed(self):  # R5 (task JSON & list)
        task_id, _ = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        client = self.client()
        with mock.patch.object(
            ConservativeContextRedactor,
            "redact_text",
            side_effect=RuntimeError(f"boom {NOISY_WORKSPACE_ERROR}"),
        ):
            with self.assertLogs("virtuoso.core.task_redaction", "WARNING") as detail_logs:
                detail_resp = client.get(f"/tasks/demo/{task_id}")
            with self.assertLogs("virtuoso.core.task_redaction", "WARNING") as list_logs:
                list_resp = client.get("/tasks", params={"project": "demo"})
        self.assertEqual(detail_resp.status_code, 200)
        detail = detail_resp.json()
        self.assertEqual(detail["workspace"]["last_error"], TASK_REDACTION_FAILED)
        self.assertEqual(detail["workspaces"][0]["last_error"], TASK_REDACTION_FAILED)
        self.assert_no_workspace_secrets(detail_resp.text)
        self.assert_failed_redaction_logs(detail_logs.output, len(NOISY_WORKSPACE_ERROR))

        self.assertEqual(list_resp.status_code, 200)
        listed = {item["id"]: item for item in list_resp.json()["tasks"]}[task_id]
        self.assertEqual(listed["workspace"]["last_error"], TASK_REDACTION_FAILED)
        self.assertEqual(listed["workspaces"][0]["last_error"], TASK_REDACTION_FAILED)
        self.assert_no_workspace_secrets(list_resp.text)
        self.assert_failed_redaction_logs(list_logs.output, len(NOISY_WORKSPACE_ERROR))

    def test_workspaces_endpoint_last_error_redacted(self):  # R3
        _, ws_id = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        workspaces = {
            item["workspace_id"]: item
            for item in self.client().get("/workspaces", params={"project": "demo"}).json()["workspaces"]
        }
        value = workspaces[ws_id]["last_error"]
        self.assert_no_workspace_secrets(value)
        self.assertIn("https://[REDACTED]@github.com/org/repo.git/", value)
        self.assertIn("Authorization: Bearer [REDACTED]", value)
        self.assertIn("git worktree add failed", value)

    def test_workspaces_endpoint_redaction_failure_fails_closed(self):  # R5 (/workspaces)
        _, ws_id = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        client = self.client()
        with mock.patch.object(
            ConservativeContextRedactor,
            "redact_text",
            side_effect=RuntimeError(f"boom {NOISY_WORKSPACE_ERROR}"),
        ), self.assertLogs("virtuoso.core.task_redaction", "WARNING") as logs:
            resp = client.get("/workspaces", params={"project": "demo"})
        self.assertEqual(resp.status_code, 200)
        workspaces = {item["workspace_id"]: item for item in resp.json()["workspaces"]}
        self.assertEqual(workspaces[ws_id]["last_error"], TASK_REDACTION_FAILED)
        self.assert_no_workspace_secrets(resp.text)
        self.assertEqual(len(logs.output), 1)
        self.assert_failed_redaction_logs(logs.output, len(NOISY_WORKSPACE_ERROR))

    def test_observability_decision_trace_workspace_last_error_redacted(self):  # R4
        task_id, _ = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        view = self.observability(task_id)
        trace_error = view["decision_trace"]["workspaces"][0]["last_error"]
        self.assert_no_workspace_secrets(trace_error)
        self.assertIn("https://[REDACTED]@github.com/org/repo.git/", trace_error)
        self.assertIn("Authorization: Bearer [REDACTED]", trace_error)
        self.assertIn("git worktree add failed", trace_error)

        page = self.client().get(f"/tasks/demo/{task_id}/observability").text
        self.assert_no_workspace_secrets(page)
        self.assertIn("https://[REDACTED]@github.com/org/repo.git/", page)
        self.assertIn("Authorization: Bearer [REDACTED]", page)

    def test_decision_trace_redaction_failure_fails_closed(self):  # R5 (_decision_trace)
        task_id, _ = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        with mock.patch.object(
            self.service.observability_service, "redactor", RaisingRedactor()
        ), self.assertLogs("virtuoso.core.task_redaction", "WARNING") as logs:
            view = self.observability(task_id)
        trace_ws = view["decision_trace"]["workspaces"][0]
        self.assertEqual(trace_ws["last_error"], TASK_REDACTION_FAILED)
        self.assert_no_workspace_secrets(json.dumps(view["decision_trace"]))
        self.assert_failed_redaction_logs(logs.output, len(NOISY_WORKSPACE_ERROR))

    # --- G: green before and after the fix -----------------------------------

    def test_non_secret_workspace_errors_byte_identical(self):  # G1
        code_task, code_ws = self.create_workspace_with_error("dependency_conflict")
        clean_task, clean_ws = self.create_workspace_with_error(CLEAN_WORKSPACE_ERROR)
        client = self.client()
        listed_tasks = {
            item["id"]: item
            for item in client.get("/tasks", params={"project": "demo"}).json()["tasks"]
        }
        listed_workspaces = {
            item["workspace_id"]: item
            for item in client.get("/workspaces", params={"project": "demo"}).json()["workspaces"]
        }
        for task_id, ws_id, expected in (
            (code_task, code_ws, "dependency_conflict"),
            (clean_task, clean_ws, CLEAN_WORKSPACE_ERROR),
        ):
            with self.subTest(task_id=task_id):
                detail = client.get(f"/tasks/demo/{task_id}").json()
                self.assertEqual(detail["workspace"]["last_error"], expected)
                self.assertEqual(detail["workspaces"][0]["last_error"], expected)
                self.assertEqual(listed_tasks[task_id]["workspace"]["last_error"], expected)
                self.assertEqual(listed_tasks[task_id]["workspaces"][0]["last_error"], expected)
                self.assertEqual(listed_workspaces[ws_id]["last_error"], expected)
                trace_ws = self.observability(task_id)["decision_trace"]["workspaces"][0]
                self.assertEqual(trace_ws["last_error"], expected)
        obs_html = client.get(f"/tasks/demo/{clean_task}/observability").text
        self.assertNotIn("<script>alert(1)</script>", obs_html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", obs_html)

    def test_none_empty_and_missing_workspace_preserved(self):  # G2
        none_task, none_ws = self.create_workspace_with_error(None)
        empty_task, empty_ws = self.create_workspace_with_error("")
        queued_task = self.service.submit_task("no workspace yet", project_name="demo").task_id
        client = self.client()
        listed_tasks = {
            item["id"]: item
            for item in client.get("/tasks", params={"project": "demo"}).json()["tasks"]
        }
        listed_workspaces = {
            item["workspace_id"]: item
            for item in client.get("/workspaces", params={"project": "demo"}).json()["workspaces"]
        }
        for task_id, ws_id, expected in (
            (none_task, none_ws, None),
            (empty_task, empty_ws, ""),
        ):
            with self.subTest(task_id=task_id, expected=expected):
                detail = client.get(f"/tasks/demo/{task_id}").json()
                self.assertEqual(detail["workspace"]["last_error"], expected)
                self.assertEqual(detail["workspaces"][0]["last_error"], expected)
                self.assertEqual(listed_tasks[task_id]["workspace"]["last_error"], expected)
                self.assertEqual(listed_tasks[task_id]["workspaces"][0]["last_error"], expected)
                self.assertEqual(listed_workspaces[ws_id]["last_error"], expected)
                trace_ws = self.observability(task_id)["decision_trace"]["workspaces"][0]
                self.assertEqual(trace_ws["last_error"], expected)
        queued_detail = client.get(f"/tasks/demo/{queued_task}").json()
        self.assertIsNone(queued_detail["workspace"])
        self.assertEqual(queued_detail["workspaces"], [])
        self.assertIsNone(listed_tasks[queued_task]["workspace"])
        self.assertEqual(listed_tasks[queued_task]["workspaces"], [])
        self.assertEqual(self.observability(queued_task)["decision_trace"]["workspaces"], [])

    def test_workspace_storage_remains_raw_after_reads(self):  # G3
        task_id, ws_id = self.create_workspace_with_error(NOISY_WORKSPACE_ERROR)
        client = self.client()
        self.assertEqual(client.get(f"/tasks/demo/{task_id}").status_code, 200)
        self.assertEqual(client.get("/tasks", params={"project": "demo"}).status_code, 200)
        self.assertEqual(client.get("/workspaces", params={"project": "demo"}).status_code, 200)
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get(f"/tasks/demo/{task_id}/observability").status_code, 200)
        self.observability(task_id)
        stored = WorkspaceStore(self.project).get(task_id, ws_id)
        self.assertEqual(stored.last_error, NOISY_WORKSPACE_ERROR)
        on_disk = json.loads(
            (self.project.tasks_dir / task_id / "workspaces" / f"{ws_id}.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(on_disk["last_error"], NOISY_WORKSPACE_ERROR)

    def test_existing_task_redaction_and_architecture_compat(self):  # G4
        nested = {"last_error": NOISY_WORKSPACE_ERROR}
        payload = {"last_error": NOISY_WORKSPACE_ERROR, "workspace": nested}
        output = redact_task_fields(payload)
        self.assert_no_workspace_secrets(output["last_error"])
        self.assertIs(output["workspace"], nested)
        self.assertEqual(nested["last_error"], NOISY_WORKSPACE_ERROR)
        arch_lines = (
            Path(__file__).resolve().parents[1] / "ARCHITECTURE.md"
        ).read_text(encoding="utf-8").splitlines()
        self.assertIn(ARCHITECTURE_NOTE, arch_lines)


if __name__ == "__main__":
    unittest.main()
