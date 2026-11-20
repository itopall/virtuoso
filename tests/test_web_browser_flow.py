"""Browser forms use opt-in Post/Redirect/Get; API clients keep JSON responses."""

import unittest

from fastapi.testclient import TestClient

from test_authorization import policy
import test_reviews_snapshot as _review_fixture
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.outbox import OutboxStore
from virtuoso.storage.review_store import ReviewStore
from web_legacy_fixture import legacy_create_app as create_app

HTML = {"response_mode": "html"}


class WebBrowserFlowTests(unittest.TestCase):
    # Reuse the git-backed project, validation profile and writing fake agent.
    # Imported as a module so the loader does not collect that suite twice.
    setUp = _review_fixture.ReviewSnapshotTests.setUp
    tearDown = _review_fixture.ReviewSnapshotTests.tearDown
    execute = _review_fixture.ReviewSnapshotTests.execute

    def client(self, service=None, **settings_overrides):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            **settings_overrides,
        )
        return TestClient(create_app(settings=settings, service=service or self.service))

    def task(self, project, task_id):
        return self.service.get_task(project, task_id).to_dict()

    def assertDashboardRedirect(self, response, task_id):
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(response.headers["location"], f"/#task-{task_id}")

    def test_upload_redirects_browser_and_keeps_json_for_api_clients(self):
        client = self.client()
        browser = client.post(
            "/upload",
            data={"description": "browser", "agent": "auto", "selected_project": "demo", **HTML},
            follow_redirects=False,
        )
        browser_task = self.service.list_tasks("demo")[0].to_dict()["id"]
        self.assertDashboardRedirect(browser, browser_task)

        api = client.post(
            "/upload",
            data={"description": "api", "agent": "auto", "selected_project": "demo"},
            follow_redirects=False,
        )
        self.assertEqual(api.status_code, 200)
        self.assertEqual(api.headers["content-type"], "application/json")
        payload = api.json()
        self.assertEqual(set(payload), {"status", "project", "task_id", "task_file"})
        self.assertEqual(payload["status"], "queued")
        self.assertEqual(payload["task_file"], f"{payload['task_id']}/task.md")

    def test_unknown_response_mode_returns_json(self):
        response = self.client().post(
            "/upload",
            data={"description": "x", "agent": "auto", "response_mode": "/evil"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "queued")

    def test_dashboard_forms_carry_field_and_rows_have_anchor(self):
        submission, detail = self.execute()
        page = self.client().get("/").text
        field = '<input type="hidden" name="response_mode" value="html">'
        self.assertIn(f'<form action="/upload" method="post" enctype="multipart/form-data">{field}', page)
        self.assertIn(f'<tr id="task-{submission.task_id}">', page)
        self.assertIn(f"/snapshot\">{field}", page)
        self.assertIn(f"/rework\">{field}", page)

    def test_snapshot_and_accept_redirect_to_task_row(self):
        submission, detail = self.execute()
        workspace_id = detail.workspaces[0].workspace_id
        client = self.client()
        snap = client.post(
            f"/workspaces/demo/{workspace_id}/snapshot", data=HTML, follow_redirects=False
        )
        self.assertDashboardRedirect(snap, submission.task_id)
        self.assertTrue(self.task("demo", submission.task_id)["workspace"]["snapshot_commit"])

        accept = client.post(
            f"/tasks/demo/{submission.task_id}/accept", data=HTML, follow_redirects=False
        )
        self.assertDashboardRedirect(accept, submission.task_id)
        self.assertEqual(
            self.task("demo", submission.task_id)["review"]["status"],
            "accepted",
        )
        landed = client.post(
            f"/tasks/demo/{submission.task_id}/accept", data=HTML
        )
        self.assertEqual(landed.status_code, 200)
        self.assertIn("text/html", landed.headers["content-type"])

    def test_revalidate_redirects_and_api_snapshot_stays_json(self):
        submission, detail = self.execute()
        workspace_id = detail.workspaces[0].workspace_id
        client = self.client()
        revalidate = client.post(
            f"/workspaces/demo/{workspace_id}/revalidate", data=HTML, follow_redirects=False
        )
        self.assertDashboardRedirect(revalidate, submission.task_id)
        snap = client.post(f"/workspaces/demo/{workspace_id}/snapshot", follow_redirects=False)
        self.assertEqual(snap.status_code, 200)
        self.assertEqual(set(snap.json()), {"commit", "created"})
        accept = client.post(f"/tasks/demo/{submission.task_id}/accept", follow_redirects=False)
        self.assertEqual(accept.status_code, 200)
        self.assertEqual(accept.json()["status"], "accepted")

    def test_rework_and_reject_redirect_and_record_reason(self):
        for decision, status in (("rework", "rework_requested"), ("reject", "rejected")):
            with self.subTest(decision=decision):
                submission, _ = self.execute()
                response = self.client().post(
                    f"/tasks/demo/{submission.task_id}/{decision}",
                    data={"reason": f"needs {decision}", **HTML},
                    follow_redirects=False,
                )
                self.assertDashboardRedirect(response, submission.task_id)
                review = self.task("demo", submission.task_id)["review"]
                self.assertEqual(review["status"], status)
                self.assertEqual(review["reason"], f"needs {decision}")

    def test_invalid_transition_stays_409_in_browser_mode(self):
        submission = self.service.submit_task("queued only", project_name="demo")
        response = self.client().post(
            f"/tasks/demo/{submission.task_id}/cancel", data=HTML, follow_redirects=False
        )
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("location", response.headers)
        accept = self.client().post(
            f"/tasks/demo/{submission.task_id}/accept", data=HTML, follow_redirects=False
        )
        self.assertNotEqual(accept.status_code, 303)

    def test_unauthorized_browser_request_is_403_not_redirect(self):
        viewer = Principal(
            "operator:viewer", PrincipalType.OPERATOR, "Viewer",
            PrincipalSource.WEB, True,
        )
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(policy(
                [(viewer, ("viewer",), ("*",))],
                {"viewer": ["task.read", "supervisor.read", "issues.read"]},
            )),
        )
        client = self.client(service=service, web_principal="operator:viewer")
        response = client.post(
            "/upload", data={"description": "denied", "agent": "auto", **HTML},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("location", response.headers)
        self.assertEqual(service.list_tasks(), [])

    def _execute_and_snapshot(self, client):
        submission, detail = self.execute()
        workspace_id = detail.workspaces[0].workspace_id
        snap = client.post(
            f"/workspaces/demo/{workspace_id}/snapshot", follow_redirects=False
        )
        self.assertEqual(snap.status_code, 200)
        return submission

    def test_accept_records_optional_reason_in_response_review_and_event(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={"reason": "  Looks good: tests passed  "},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "accepted")
        self.assertEqual(payload["reason"], "Looks good: tests passed")

        stored = ReviewStore(self.project).get(submission.task_id, payload["review_id"])
        self.assertEqual(stored.reason, "Looks good: tests passed")
        self.assertEqual(
            self.task("demo", submission.task_id)["review"]["reason"],
            "Looks good: tests passed",
        )

        records, _ = OutboxStore(self.project).scan()
        accepted_events = [
            item
            for item in records
            if item.event_name == "review.accepted" and item.task_id == submission.task_id
        ]
        self.assertEqual(len(accepted_events), 1)
        self.assertEqual(accepted_events[0].payload["reason"], "Looks good: tests passed")
        audit = [
            item
            for item in read_audit_log(self.project.log_path)
            if item.get("event_id") == payload["event_id"]
        ]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["payload"]["reason"], "Looks good: tests passed")

    def test_accept_omitted_or_whitespace_reason_remains_none(self):
        client = self.client()
        for case, data in (("omitted", None), ("whitespace", {"reason": "   \t\n  "})):
            with self.subTest(case=case):
                submission = self._execute_and_snapshot(client)
                response = client.post(
                    f"/tasks/demo/{submission.task_id}/accept",
                    data=data,
                    follow_redirects=False,
                )
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(payload["status"], "accepted")
                self.assertIsNone(payload["reason"])
                stored = ReviewStore(self.project).get(
                    submission.task_id, payload["review_id"]
                )
                self.assertIsNone(stored.reason)
                records, _ = OutboxStore(self.project).scan()
                accepted_events = [
                    item
                    for item in records
                    if item.event_name == "review.accepted"
                    and item.task_id == submission.task_id
                ]
                self.assertEqual(len(accepted_events), 1)
                self.assertIsNone(accepted_events[0].payload["reason"])

    def test_accept_long_reason_preserves_full_review_reason_and_truncates_event_payload(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        long_reason = ("A" * 500) + ("B" * 250)
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={"reason": f"  {long_reason}  "},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["reason"], long_reason)

        stored = ReviewStore(self.project).get(submission.task_id, payload["review_id"])
        self.assertEqual(stored.reason, long_reason)
        self.assertEqual(len(stored.reason or ""), 750)

        records, _ = OutboxStore(self.project).scan()
        accepted_events = [
            item
            for item in records
            if item.event_name == "review.accepted" and item.task_id == submission.task_id
        ]
        self.assertEqual(len(accepted_events), 1)
        self.assertEqual(accepted_events[0].payload["reason"], long_reason[:500])
        self.assertEqual(len(accepted_events[0].payload["reason"]), 500)
        audit = [
            item
            for item in read_audit_log(self.project.log_path)
            if item.get("event_id") == payload["event_id"]
        ]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["payload"]["reason"], long_reason[:500])

    def test_accept_reason_over_2000_chars_returns_400(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={"reason": "x" * 2001},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("2000", response.json()["detail"])


    # --- #57: dashboard accept form carries an optional reason -------------

    def _accept_form(self, page, task_id):
        start = page.index(f'<form method="post" action="/tasks/demo/{task_id}/accept">')
        return page[start:page.index("</form>", start)]

    def test_dashboard_accept_form_has_optional_reason_input(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        form = self._accept_form(client.get("/").text, submission.task_id)
        self.assertIn(
            '<input name="reason" maxlength="2000" placeholder="Reason (optional)">', form
        )
        self.assertNotIn("required", form)

    def test_browser_accept_with_reason_redirects_and_records_stripped_reason(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={**HTML, "reason": "  Approved from dashboard  "},
            follow_redirects=False,
        )
        self.assertDashboardRedirect(response, submission.task_id)
        review = self.task("demo", submission.task_id)["review"]
        self.assertEqual(review["status"], "accepted")
        self.assertEqual(review["reason"], "Approved from dashboard")

    def test_browser_accept_with_empty_or_whitespace_reason_records_none(self):
        client = self.client()
        for case, reason in (("empty", ""), ("whitespace", "   ")):
            with self.subTest(case=case):
                submission = self._execute_and_snapshot(client)
                response = client.post(
                    f"/tasks/demo/{submission.task_id}/accept",
                    data={**HTML, "reason": reason},
                    follow_redirects=False,
                )
                self.assertDashboardRedirect(response, submission.task_id)
                review = self.task("demo", submission.task_id)["review"]
                self.assertEqual(review["status"], "accepted")
                self.assertIsNone(review["reason"])

    def test_browser_accept_with_reason_over_2000_chars_returns_400_without_redirect(self):
        client = self.client()
        submission = self._execute_and_snapshot(client)
        before = self.task("demo", submission.task_id)["review"]["status"]
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={**HTML, "reason": "x" * 2001},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("location", response.headers)
        self.assertEqual(before, "pending")
        self.assertEqual(self.task("demo", submission.task_id)["review"]["status"], "pending")

    XSS_REASON = '<script>alert("xss")</script>'

    def _accept_with_xss_reason(self, client):
        submission = self._execute_and_snapshot(client)
        response = client.post(
            f"/tasks/demo/{submission.task_id}/accept",
            data={**HTML, "reason": self.XSS_REASON},
            follow_redirects=False,
        )
        self.assertDashboardRedirect(response, submission.task_id)
        return submission

    def test_accept_reason_is_html_escaped_on_live_page(self):
        client = self.client()
        submission = self._accept_with_xss_reason(client)
        page = client.get(f"/tasks/demo/{submission.task_id}/live")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<script>", page.text)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", page.text)

    def test_accept_reason_is_html_escaped_in_observability_timeline(self):
        client = self.client()
        submission = self._accept_with_xss_reason(client)
        page = client.get(f"/tasks/demo/{submission.task_id}/observability")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("<script>", page.text)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", page.text)


if __name__ == "__main__":
    unittest.main()
