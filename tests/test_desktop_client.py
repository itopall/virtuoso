"""Unit tests for Virtuoso Desktop API Client."""

import unittest
from unittest.mock import MagicMock, patch

import env_guards  # noqa: E402

env_guards.require_pyside6_module()

from virtuoso.ui.desktop.api_client import (
    UPLOAD_TIMEOUT_SECONDS,
    multipart_body,
    read_attachment,
    PLAN_GENERATION_TIMEOUT_SECONDS,
    PLAN_PUBLISH_TIMEOUT_SECONDS,
    DaemonConnectionError,
    DesktopApiClient,
)


class TestDesktopApiClient(unittest.TestCase):
    def test_client_initialization_tcp(self):
        client = DesktopApiClient(base_url="http://127.0.0.1:8000")
        self.assertFalse(client.is_uds)
        self.assertEqual(client.host, "127.0.0.1")
        self.assertEqual(client.port, 8000)
        self.assertEqual(client.base_url, "http://127.0.0.1:8000")

    def test_client_initialization_uds(self):
        client = DesktopApiClient(socket_path="/run/user/1000/virtuoso.sock")
        self.assertTrue(client.is_uds)
        self.assertEqual(client.socket_path, "/run/user/1000/virtuoso.sock")
        self.assertEqual(client.base_url, "unix:///run/user/1000/virtuoso.sock")

    def test_reconfigure_switches_between_tcp_and_socket_in_place(self):
        client = DesktopApiClient(base_url="https://example.test:9443")
        self.assertTrue(client.is_https)
        client.reconfigure("http://127.0.0.1:8000", "/run/user/1000/virtuoso/control.sock")
        self.assertTrue(client.is_uds)
        self.assertFalse(client.is_https)
        self.assertEqual(client.socket_path, "/run/user/1000/virtuoso/control.sock")
        self.assertEqual(client.base_url, "unix:///run/user/1000/virtuoso/control.sock")
        client.reconfigure("http://127.0.0.1:8123/", "")
        self.assertFalse(client.is_uds)
        self.assertIsNone(client.socket_path)
        self.assertEqual((client.host, client.port), ("127.0.0.1", 8123))
        self.assertEqual(client.base_url, "http://127.0.0.1:8123")

    @patch.object(DesktopApiClient, "request")
    def test_get_operations_policy(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"agent_policy_baseline": "desktop"}
        self.assertEqual(client.get_operations_policy(), {"agent_policy_baseline": "desktop"})
        mock_request.assert_called_with("GET", "/operations/policy")

    @patch.object(DesktopApiClient, "request")
    def test_get_operations_release(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"installed": False}
        self.assertEqual(client.get_operations_release(), {"installed": False})
        mock_request.assert_called_with("GET", "/operations/release")

    def test_request_timeout_overrides_the_connection_default(self):
        client = DesktopApiClient(base_url="http://127.0.0.1:8000", timeout=10.0)
        conn = MagicMock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b"{}"
        with patch.object(client, "_get_connection", return_value=conn):
            client.request("POST", "/x", timeout=900.0)
            self.assertEqual(conn.timeout, 900.0)
            conn.timeout = 10.0
            client.request("GET", "/x")
            self.assertEqual(conn.timeout, 10.0)

    def test_multipart_body_carries_fields_and_one_file(self):
        from email.parser import BytesParser
        from email.policy import HTTP

        body, content_type = multipart_body(
            {"description": "Görev", "agent": "auto"},
            {"file": ('a"b\r\nc.png', b"\x00\r\n--x", "image/png")},
        )
        message = BytesParser(policy=HTTP).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + body
        )
        parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        self.assertEqual(parts["description"].get_payload(decode=True).decode(), "Görev")
        self.assertEqual(parts["agent"].get_payload(decode=True), b"auto")
        upload = parts["file"]
        self.assertEqual(upload.get_filename(), "a_b__c.png")
        self.assertEqual(upload.get_content_type(), "image/png")
        self.assertEqual(upload.get_payload(decode=True), b"\x00\r\n--x")

    def test_request_sends_files_as_multipart(self):
        client = DesktopApiClient(base_url="http://127.0.0.1:8000")
        conn = MagicMock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b"{}"
        with patch.object(client, "_get_connection", return_value=conn):
            client.request("POST", "/upload", data={"agent": "auto"}, files={"file": ("a.txt", b"x", "text/plain")})
        headers = conn.request.call_args.kwargs["headers"]
        self.assertTrue(headers["Content-Type"].startswith("multipart/form-data; boundary=virtuoso-"))
        self.assertIn(b'filename="a.txt"', conn.request.call_args.kwargs["body"])

    def test_read_attachment_names_type_and_limit(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "ekran.png"
            image.write_bytes(b"12345")
            self.assertEqual(read_attachment(str(image)), ("ekran.png", b"12345", "image/png"))
            blob = Path(tmp) / "veri"
            blob.write_bytes(b"x")
            self.assertEqual(read_attachment(str(blob))[2], "application/octet-stream")
            with patch("virtuoso.ui.desktop.api_client.ATTACHMENT_READ_LIMIT_BYTES", 4):
                with self.assertRaises(ValueError):
                    read_attachment(str(image))
            with self.assertRaises(ValueError):
                read_attachment(tmp + "/")
            with self.assertRaises(OSError):
                read_attachment(str(Path(tmp) / "yok.png"))

    @patch.object(DesktopApiClient, "request")
    def test_submit_task_with_attachment_uses_the_web_file_field(self, mock_request):
        import tempfile
        from pathlib import Path

        client = DesktopApiClient()
        mock_request.return_value = {"task_id": "t"}
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "ekran.png"
            image.write_bytes(b"png")
            client.submit_task("  incele ", project="p", attachment_path=str(image))
        mock_request.assert_called_once_with(
            "POST", "/upload",
            data={"description": "incele", "agent": "auto", "selected_project": "p"},
            files={"file": ("ekran.png", b"png", "image/png")},
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )

    @patch.object(DesktopApiClient, "request")
    def test_submit_task_with_new_project_sends_only_the_new_name(self, mock_request):
        # #179: a named new project goes as new_project, never as selected_project.
        client = DesktopApiClient()
        mock_request.return_value = {"task_id": "t", "project": "yeni-proje"}
        client.submit_task("ekle", project="ignored", new_project=" yeni-proje ")
        mock_request.assert_called_once_with(
            "POST", "/upload",
            data={"description": "ekle", "agent": "auto", "new_project": "yeni-proje"},
        )

    def test_connection_error_on_unreachable_host(self):
        # Choose a port that is guaranteed not to have a server
        client = DesktopApiClient(base_url="http://127.0.0.1:59999", timeout=0.5)
        with self.assertRaises(DaemonConnectionError) as ctx:
            client.health()
        self.assertIn("Virtuoso daemon", str(ctx.exception))
        self.assertIn("start_system.sh", str(ctx.exception))

    @patch.object(DesktopApiClient, "request")
    def test_api_client_methods(self, mock_request):
        client = DesktopApiClient()

        # health
        mock_request.return_value = {"status": "ok"}
        res = client.health()
        self.assertEqual(res, {"status": "ok"})
        mock_request.assert_called_with("GET", "/health")

        # list_projects
        mock_request.return_value = {"projects": ["proj1", "proj2"]}
        projects = client.list_projects()
        self.assertEqual(projects, ["proj1", "proj2"])
        mock_request.assert_called_with("GET", "/projects")

        # list_tasks
        mock_request.return_value = {"tasks": [{"id": "task-1"}]}
        tasks = client.list_tasks(project="proj1")
        self.assertEqual(tasks, [{"id": "task-1"}])
        mock_request.assert_called_with("GET", "/tasks", params={"project": "proj1"})

        # get_task
        mock_request.return_value = {"state": {"id": "task-1"}}
        task = client.get_task("proj1", "task-1")
        self.assertEqual(task["state"]["id"], "task-1")
        mock_request.assert_called_with("GET", "/tasks/proj1/task-1")

        # get_task_logs
        mock_request.return_value = {"content": "log output", "returned_lines": 1}
        logs = client.get_task_logs("proj1", "task-1", tail=50)
        self.assertEqual(logs["content"], "log output")
        mock_request.assert_called_with("GET", "/tasks/proj1/task-1/logs", params={"tail": 50})

        # accept_task
        mock_request.return_value = {"status": "accepted"}
        res = client.accept_task("proj1", "task-1")
        self.assertEqual(res, {"status": "accepted"})
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/accept", data={})

        # accept_task with an optional reason (#61): sent stripped, blank omitted
        client.accept_task("proj1", "task-1", "  Looks good  ")
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/accept", data={"reason": "Looks good"}
        )
        client.accept_task("proj1", "task-1", "   ")
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/accept", data={})
        client.accept_task("proj1", "task-1", None)
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/accept", data={})

        # rework_task
        mock_request.return_value = {"status": "rework_requested"}
        res = client.rework_task("proj1", "task-1", "Fix tests")
        self.assertEqual(res, {"status": "rework_requested"})
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/rework", data={"reason": "Fix tests"})

        # rework_task validation
        with self.assertRaises(ValueError):
            client.rework_task("proj1", "task-1", "   ")

        # reject_task
        mock_request.return_value = {"status": "rejected"}
        res = client.reject_task("proj1", "task-1", "Not acceptable")
        self.assertEqual(res, {"status": "rejected"})
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/reject", data={"reason": "Not acceptable"})

        # task lifecycle: cancel / retry / resume
        for method, path in (
            (client.cancel_task, "cancel"),
            (client.retry_task, "retry"),
            (client.resume_task, "resume"),
        ):
            mock_request.return_value = {"id": "task-1"}
            self.assertEqual(method("proj1", "task-1"), {"id": "task-1"})
            mock_request.assert_called_with("POST", f"/tasks/proj1/task-1/{path}", data={})

        # workspace review actions: snapshot / revalidate
        for method, path in (
            (client.snapshot_workspace, "snapshot"),
            (client.revalidate_workspace, "revalidate"),
        ):
            mock_request.return_value = {"status": "ok"}
            self.assertEqual(method("proj1", "ws-1"), {"status": "ok"})
            mock_request.assert_called_with("POST", f"/workspaces/proj1/ws-1/{path}", data={})

        # approve_plan
        mock_request.return_value = {"status": "approved"}
        res = client.approve_plan("proj1", "goal-1", "plan-1")
        self.assertEqual(res, {"status": "approved"})
        # Accepted-node changes are never acknowledged by default.
        mock_request.assert_called_with(
            "POST",
            "/goals/proj1/goal-1/plans/plan-1/approved",
            data={"reason": "Approved via Virtuoso Desktop"}
        )
        client.approve_plan("proj1", "goal-1", "plan-1", high_impact_acknowledged=True)
        mock_request.assert_called_with(
            "POST",
            "/goals/proj1/goal-1/plans/plan-1/approved",
            data={"reason": "Approved via Virtuoso Desktop", "high_impact_acknowledged": "true"}
        )

        # reject_plan: reason is mandatory and stripped
        mock_request.return_value = {"decision": {"status": "rejected"}}
        client.reject_plan("proj1", "goal-1", "plan-1", "  Kapsam yanlış  ")
        mock_request.assert_called_with(
            "POST", "/goals/proj1/goal-1/plans/plan-1/rejected", data={"reason": "Kapsam yanlış"}
        )
        mock_request.reset_mock()
        with self.assertRaises(ValueError):
            client.reject_plan("proj1", "goal-1", "plan-1", "   ")
        mock_request.assert_not_called()

        # delegation summary (#88 P1-2)
        mock_request.return_value = {"delegations": []}
        client.get_task_delegations("proj1", "task-1")
        mock_request.assert_called_with("GET", "/tasks/proj1/task-1/delegations.json")

        # delegation decisions (#88 P1-2)
        mock_request.return_value = {"decision": {}}
        client.decide_delegation("proj1", "task-1", "del-1", "approved", " ok ", allow_parent_agent=True)
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/approved",
            data={"reason": "ok", "allow_parent_agent": "true"},
        )
        client.decide_delegation("proj1", "task-1", "del-1", "approved")
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/approved", data={"reason": ""}
        )
        # Rejection never carries the parent-agent flag.
        client.decide_delegation("proj1", "task-1", "del-1", "rejected", "kapsam dışı", allow_parent_agent=True)
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/rejected", data={"reason": "kapsam dışı"}
        )
        # Modify-and-approve sends the Web form's fields: modified_output JSON, reason, flag.
        client.decide_delegation(
            "proj1", "task-1", "del-1", "modified", " daralt ",
            allow_parent_agent=True, modified={"title": "Yeni başlık", "preferred_roles": []},
        )
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/modified",
            data={
                "reason": "daralt",
                "modified_output": '{"preferred_roles": [], "title": "Yeni başlık"}',
                "allow_parent_agent": "true",
            },
        )
        mock_request.reset_mock()
        for decision, reason in (("rejected", "  "), ("modified", "x"), ("continuations", "x")):
            with self.assertRaises(ValueError):
                client.decide_delegation("proj1", "task-1", "del-1", decision, reason)
        with self.assertRaises(ValueError):
            client.decide_delegation("proj1", "task-1", "del-1", "modified", "x", modified={})
        mock_request.assert_not_called()

        # goal list and plan summary (#88 P1-3)
        mock_request.return_value = {"goals": []}
        client.list_goals("proj1")
        mock_request.assert_called_with("GET", "/projects/proj1/goals.json")
        client.get_goal_summary("proj1", "goal_1")
        mock_request.assert_called_with("GET", "/goals/proj1/goal_1/summary.json")

        # goal creation and plan generation (#88 P1-3)
        client.create_goal("proj1", "  Ship  ", "  Do it  ")
        mock_request.assert_called_with(
            "POST", "/goals", data={"project": "proj1", "title": "Ship", "description": "Do it"}
        )
        client.generate_plan("proj1", "goal_1", "fake")
        mock_request.assert_called_with(
            "POST", "/goals/proj1/goal_1/plans", data={"planner_name": "fake"},
            timeout=PLAN_GENERATION_TIMEOUT_SECONDS,
        )
        client.generate_replan("proj1", "goal_1", "req_1", "fake")
        mock_request.assert_called_with(
            "POST", "/goals/proj1/goal_1/replans/req_1/plans", data={"planner_name": "fake"},
            timeout=PLAN_GENERATION_TIMEOUT_SECONDS,
        )
        client.activate_plan("proj1", "goal_1", "ver_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/versions/ver_1/activate")
        client.cancel_plan("proj1", "goal_1", "ver_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/versions/ver_1/cancel")

        # plan integration and publish (#88 P1-3)
        long = {"timeout": PLAN_PUBLISH_TIMEOUT_SECONDS}
        client.create_plan_integration("proj1", "goal_1", "ver_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/versions/ver_1/integrations", data={}, **long)
        client.create_plan_integration("proj1", "goal_1", "ver_1", " main ")
        mock_request.assert_called_with(
            "POST", "/goals/proj1/goal_1/versions/ver_1/integrations", data={"target_branch": "main"}, **long
        )
        client.validate_plan_integration("proj1", "goal_1", "int_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/integrations/int_1/validate", **long)
        client.create_plan_publish("proj1", "goal_1", "int_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/integrations/int_1/publishes", **long)
        client.preflight_plan_publish("proj1", "goal_1", "pub_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/plan-publishes/pub_1/preflight", **long)
        client.publish_plan("proj1", "goal_1", "pub_1")
        mock_request.assert_called_with("POST", "/goals/proj1/goal_1/plan-publishes/pub_1/publish", **long)
        mock_request.reset_mock()
        for title, description in (("", "x"), ("x", " "), ("x" * 301, "x"), ("x", "x" * 32001)):
            with self.assertRaises(ValueError):
                client.create_goal("proj1", title, description)
        mock_request.assert_not_called()

        # artifact view and decisions (#88 P1-2)
        mock_request.return_value = {"artifacts": []}
        client.get_task_artifacts("proj1", "task-s")
        mock_request.assert_called_with("GET", "/tasks/proj1/task-s/artifacts.json")
        client.decide_artifact("proj1", "task-s", "art-1", "accepted")
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-s/artifacts/art-1/accepted", data={"reason": ""}
        )
        client.decide_artifact("proj1", "task-s", "art-1", "rejected", " eksik ")
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-s/artifacts/art-1/rejected", data={"reason": "eksik"}
        )
        mock_request.reset_mock()
        for decision, reason in (("rejected", " "), ("handoffs", "x")):
            with self.assertRaises(ValueError):
                client.decide_artifact("proj1", "task-s", "art-1", decision, reason)
        mock_request.assert_not_called()

        # parent continuation (#88 P1-2)
        mock_request.return_value = {"continuation_id": "c1"}
        client.continue_parent("proj1", "task-1", "del-1", ["a1", "a2", "a1"], "  Bulguları uygula  ", carry_source_snapshot=True)
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/continuations",
            data={"artifact_ids": "a1,a2", "instruction": "Bulguları uygula", "carry_source_snapshot": "1"},
        )
        # Empty instruction and no snapshot keep the legacy continuation.
        client.continue_parent("proj1", "task-1", "del-1", ["a1"], "   ")
        mock_request.assert_called_with(
            "POST", "/tasks/proj1/task-1/delegations/del-1/continuations", data={"artifact_ids": "a1"}
        )
        mock_request.reset_mock()
        with self.assertRaises(ValueError):
            client.continue_parent("proj1", "task-1", "del-1", [])
        mock_request.assert_not_called()

        # request_replan
        mock_request.return_value = {"status": "replan_requested"}
        res = client.request_replan("proj1", "goal-1", "v1", "Scope changed")
        self.assertEqual(res, {"status": "replan_requested"})
        mock_request.assert_called_with(
            "POST",
            "/goals/proj1/goal-1/versions/v1/replans",
            data={"reason": "Scope changed"}
        )

        # publish proposal & preflight & execute
        mock_request.return_value = {"publish_id": "pub-1"}
        res = client.create_publish_proposal("proj1", "task-1", target_branch="master")
        self.assertEqual(res, {"publish_id": "pub-1"})
        mock_request.assert_called_with("POST", "/tasks/proj1/task-1/publishes", data={"target_branch": "master"})

        mock_request.return_value = {
            "publish_id": "pub-1",
            "status": "ready",
            "preflight_result": {"changed_files": ["a.py"], "conflicted_files": []},
            "failure_reason": None,
        }
        res = client.preflight_publish("proj1", "task-1", "pub-1")
        self.assertEqual(res["status"], "ready")
        self.assertIn("preflight_result", res)
        mock_request.assert_called_with("POST", "/publishes/proj1/task-1/pub-1/preflight", data={})

        mock_request.return_value = {"status": "published"}
        res = client.execute_publish("proj1", "task-1", "pub-1")
        self.assertEqual(res, {"status": "published"})
        mock_request.assert_called_with("POST", "/publishes/proj1/task-1/pub-1/publish", data={})

    @patch.object(DesktopApiClient, "request")
    def test_target_sync_calls(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {"relation": "behind"}
        self.assertEqual(client.preview_target_sync("my proj"), {"relation": "behind"})
        mock_request.assert_called_with("POST", "/projects/my%20proj/sync-target/preview", data={})
        client.sync_target("p", "a" * 40, "b" * 40)
        mock_request.assert_called_with("POST", "/projects/p/sync-target", data={
            "confirm": "fast_forward_target", "expected_local_head": "a" * 40,
            "expected_remote_head": "b" * 40,
        })
        mock_request.return_value = "x"
        self.assertEqual(client.preview_target_sync("p"), {})
        self.assertEqual(client.sync_target("p", "a", "b"), {})
        mock_request.reset_mock()
        with self.assertRaises(ValueError):
            client.sync_target("p", "", "b" * 40)
        mock_request.assert_not_called()

    @patch.object(DesktopApiClient, "request")
    def test_refresh_pull_request_returns_only_status_fields(self, mock_request):
        client = DesktopApiClient()
        mock_request.return_value = {
            "pr_record_id": "pr_1", "remote_state": "open", "checks_state": "failure",
            "checks": [{"name": "unit"}, {"name": "lint"}], "body_summary": "uzun gövde",
        }
        res = client.refresh_pull_request("proj 1", "pr_1/x")
        mock_request.assert_called_with(
            "POST", "/remote/proj%201/pull-requests/pr_1%2Fx/refresh", data={}
        )
        self.assertEqual(res, {
            "pr_record_id": "pr_1", "remote_state": "open",
            "checks_state": "failure", "checks_count": 2,
        })
        mock_request.return_value = "unexpected"
        self.assertEqual(client.refresh_pull_request("p", "pr_2"), {
            "pr_record_id": "pr_2", "remote_state": "unknown",
            "checks_state": "unknown", "checks_count": 0,
        })

    @patch.object(DesktopApiClient, "request")
    def test_get_workspace_diff_uses_json_endpoint_without_html_scraping(self, mock_request):
        client = DesktopApiClient("http://127.0.0.1:8000")
        raw_patch = "diff --git a/a.html b/a.html\n+<pre>&amp;raw</pre>\n"
        mock_request.return_value = {
            "workspace_id": "ws_1",
            "patch": raw_patch,
            "changed_files": ["a.html"],
            "truncated": False,
            "byte_count": len(raw_patch),
        }
        diff = client.get_workspace_diff("proj1", "ws_1")
        mock_request.assert_called_with("GET", "/workspaces/proj1/ws_1/diff.json")
        # Patch containing <pre> and entities is preserved verbatim (no HTML scraping/unescaping)
        self.assertEqual(diff, raw_patch)

        mock_request.return_value = {
            "workspace_id": "ws_1",
            "patch": "partial diff",
            "changed_files": ["a.html"],
            "truncated": True,
            "byte_count": 12,
        }
        trunc_diff = client.get_workspace_diff("proj1", "ws_1")
        self.assertEqual(trunc_diff, "partial diff\n\n[DIFF TRUNCATED]")


if __name__ == "__main__":
    unittest.main()
