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


if __name__ == "__main__":
    unittest.main()
