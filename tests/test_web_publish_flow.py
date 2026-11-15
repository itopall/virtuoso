"""Browser publish workflow: opt-in redirects, explicit stages, unchanged JSON and guards."""

import unittest

from fastapi.testclient import TestClient

import test_publish as _publish_fixture
from test_authorization import policy
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationService,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.gateways.web import _publish_stages
from web_legacy_fixture import legacy_create_app as create_app

HTML = {"response_mode": "html"}
FIELD = '<input type="hidden" name="response_mode" value="html">'
git = _publish_fixture.git


class WebPublishFlowTests(unittest.TestCase):
    # Imported as a module so the loader does not collect that suite twice.
    setUp = _publish_fixture.PublishBoundaryTests.setUp
    tearDown = _publish_fixture.PublishBoundaryTests.tearDown
    profile = _publish_fixture.PublishBoundaryTests.profile
    accepted = _publish_fixture.PublishBoundaryTests.accepted

    def client(self, service=None, **overrides):
        settings = Settings(
            repository_root=self.root,
            projects_root=self.projects,
            agent_config=self.root / "agents.json",
            plugin_root=self.root / "plugins",
            **overrides,
        )
        return TestClient(create_app(settings=settings, service=service or self.service))

    def publish_record(self, task_id):
        return self.service.get_task("demo", task_id).to_dict()["publish"]

    def head(self):
        return git(self.project.project_path, "rev-parse", "HEAD")

    def assertPublishRedirect(self, response, publish_id):
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(response.headers["location"], f"/#publish-{publish_id}")

    def assertJsonError(self, response, status):
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn("location", response.headers)
        self.assertEqual(response.headers["content-type"], "application/json")

    def assertBrowserError(self, response, status):
        """Browser-mode errors keep their status but render an escaped HTML page."""
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn("location", response.headers)
        self.assertTrue(response.headers["content-type"].startswith("text/html"))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn('<a href="/">Kontrol Merkezine dön</a>', response.text)

    def propose(self, client, task_id):
        response = client.post(f"/tasks/demo/{task_id}/publishes", data=HTML, follow_redirects=False)
        publish_id = self.publish_record(task_id)["publish_id"]
        self.assertPublishRedirect(response, publish_id)
        return publish_id

    def test_browser_walks_proposal_preflight_authorize_publish(self):
        submission, _, _, _ = self.accepted()
        task_id = submission.task_id
        client = self.client()

        publish_id = self.propose(client, task_id)
        page = client.get("/").text
        self.assertIn(f'id="publish-{publish_id}"', page)
        self.assertIn("● Preflight", page)
        self.assertIn(f"/preflight\">{FIELD}", page)

        preflight = client.post(f"/publishes/demo/{task_id}/{publish_id}/preflight", data=HTML, follow_redirects=False)
        self.assertPublishRedirect(preflight, publish_id)
        self.assertEqual(self.publish_record(task_id)["status"], "ready")
        page = client.get("/").text
        self.assertIn("✓ Proposal → ✓ Preflight → ● Authorization → ○ Publish", page)
        self.assertIn(">Authorize</button>", page)
        self.assertIn(">Publish</button>", page)

        authorize = client.post(f"/publishes/demo/{task_id}/{publish_id}/authorize", data=HTML, follow_redirects=False)
        self.assertPublishRedirect(authorize, publish_id)
        record = self.publish_record(task_id)
        self.assertEqual(record["status"], "authorized")
        self.assertEqual(self.head(), self.initial, "authorization must not merge")
        page = client.get("/").text
        self.assertIn("✓ Authorization → ● Publish", page)
        self.assertNotIn(">Authorize</button>", page)
        self.assertNotIn(">Cancel Publish</button>", page)

        published = client.post(f"/publishes/demo/{task_id}/{publish_id}/publish", data=HTML, follow_redirects=False)
        self.assertPublishRedirect(published, publish_id)
        self.assertEqual(self.publish_record(task_id)["status"], "published")
        self.assertNotEqual(self.head(), self.initial)
        page = client.get("/").text
        self.assertIn("✓ Authorization → ✓ Publish", page)
        self.assertNotIn(">Publish</button>", page)

    def test_api_clients_keep_json_and_ready_publish_still_authorizes_implicitly(self):
        submission, _, _, _ = self.accepted()
        task_id = submission.task_id
        client = self.client()
        proposal = client.post(f"/tasks/demo/{task_id}/publishes", follow_redirects=False)
        self.assertEqual(proposal.status_code, 200)
        self.assertEqual(proposal.json()["status"], "proposed")
        publish_id = proposal.json()["publish_id"]
        ready = client.post(f"/publishes/demo/{task_id}/{publish_id}/preflight", follow_redirects=False)
        self.assertEqual(ready.json()["status"], "ready")
        published = client.post(f"/publishes/demo/{task_id}/{publish_id}/publish", follow_redirects=False)
        self.assertEqual(published.status_code, 200)
        self.assertEqual(published.json()["status"], "published")
        self.assertTrue(published.json()["authorized_by"])

    def test_failed_preflight_redirects_shows_failure_and_offers_no_publish(self):
        submission, _, _, _ = self.accepted("file.txt", "task version\n")
        (self.project.project_path / "file.txt").write_text("target version\n")
        git(self.project.project_path, "add", "file.txt")
        git(self.project.project_path, "commit", "-m", "target divergence")
        target = self.head()
        client = self.client()
        publish_id = self.propose(client, submission.task_id)

        response = client.post(
            f"/publishes/demo/{submission.task_id}/{publish_id}/preflight", data=HTML, follow_redirects=False
        )
        self.assertPublishRedirect(response, publish_id)
        self.assertEqual(self.publish_record(submission.task_id)["status"], "conflicted")
        page = client.get("/").text
        self.assertIn("✓ Proposal → ✗ Preflight → ○ Authorization → ○ Publish", page)
        self.assertNotIn(">Authorize</button>", page)
        self.assertNotIn(">Publish</button>", page)
        self.assertIn(">Run/Re-run Preflight</button>", page)
        for action in ("authorize", "publish"):
            with self.subTest(action=action):
                self.assertBrowserError(client.post(
                    f"/publishes/demo/{submission.task_id}/{publish_id}/{action}",
                    data=HTML, follow_redirects=False,
                ), 409)
        self.assertEqual(self.head(), target)

    def test_invalid_transitions_show_409_page_and_api_stays_json(self):
        submission, _, _, _ = self.accepted()
        client = self.client()
        publish_id = self.propose(client, submission.task_id)
        base = f"/publishes/demo/{submission.task_id}/{publish_id}"
        for action in ("authorize", "publish"):
            with self.subTest(action=action):
                self.assertBrowserError(client.post(f"{base}/{action}", data=HTML, follow_redirects=False), 409)
        self.assertJsonError(client.post(f"{base}/publish", follow_redirects=False), 409)
        self.assertEqual(self.publish_record(submission.task_id)["status"], "proposed")
        client.post(f"{base}/preflight", data=HTML, follow_redirects=False)
        client.post(f"{base}/authorize", data=HTML, follow_redirects=False)
        self.assertBrowserError(client.post(f"{base}/cancel", data=HTML, follow_redirects=False), 409)
        self.assertEqual(self.publish_record(submission.task_id)["status"], "authorized")
        self.assertEqual(self.head(), self.initial)

    def test_cancel_redirects_and_ends_lifecycle(self):
        submission, _, _, _ = self.accepted()
        client = self.client()
        publish_id = self.propose(client, submission.task_id)
        self.assertIn(">Cancel Publish</button>", client.get("/").text)
        response = client.post(
            f"/publishes/demo/{submission.task_id}/{publish_id}/cancel", data=HTML, follow_redirects=False
        )
        self.assertPublishRedirect(response, publish_id)
        self.assertEqual(self.publish_record(submission.task_id)["status"], "cancelled")
        page = client.get("/").text
        self.assertIn("✓ Proposal → – Preflight", page)
        self.assertNotIn(">Cancel Publish</button>", page)
        self.assertIn(">Create Publish Proposal</button>", page)
        again = self.propose(client, submission.task_id)
        self.assertNotEqual(again, publish_id)
        self.assertEqual(self.publish_record(submission.task_id)["status"], "proposed")

    def test_unauthorized_publish_actions_show_403_page_and_api_stays_json(self):
        submission, _, _, _ = self.accepted()
        task_id = submission.task_id
        publish_id = self.propose(self.client(), task_id)
        self.client().post(f"/publishes/demo/{task_id}/{publish_id}/preflight", data=HTML)
        viewer = Principal("operator:viewer", PrincipalType.OPERATOR, "Viewer", PrincipalSource.WEB, True)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.projects,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(policy(
                [(viewer, ("viewer",), ("*",))],
                {"viewer": ["task.read", "supervisor.read", "issues.read"]},
            )),
            workspace_mode="worktree",
            workspace_manager=self.worktrees,
            validation_pipeline=self.service.validation_pipeline,
            publish_vcs=self.publisher,
            integration_root=self.projects / ".virtuoso" / "integration",
        )
        client = self.client(service=service, web_principal="operator:viewer")
        page = client.get("/").text
        self.assertNotIn(">Authorize</button>", page)
        self.assertNotIn(">Publish</button>", page)
        self.assertBrowserError(client.post(f"/tasks/demo/{task_id}/publishes", data=HTML, follow_redirects=False), 403)
        for action in ("preflight", "authorize", "publish", "cancel"):
            with self.subTest(action=action):
                self.assertBrowserError(client.post(
                    f"/publishes/demo/{task_id}/{publish_id}/{action}", data=HTML, follow_redirects=False
                ), 403)
        self.assertJsonError(client.post(f"/publishes/demo/{task_id}/{publish_id}/publish"), 403)
        self.assertEqual(self.publish_record(task_id)["status"], "ready")
        self.assertEqual(self.head(), self.initial)


class PublishStagesRenderTests(unittest.TestCase):
    def render(self, status, **extra):
        return _publish_stages({"publish_id": "publish_x", "status": status, **extra})

    def test_stage_marks_per_status(self):
        cases = {
            "proposed": "✓ Proposal → ● Preflight → ○ Authorization → ○ Publish",
            "checking": "✓ Proposal → … Preflight → ○ Authorization → ○ Publish",
            "ready": "✓ Proposal → ✓ Preflight → ● Authorization → ○ Publish",
            "validation_failed": "✓ Proposal → ✗ Preflight → ○ Authorization → ○ Publish",
            "authorized": "✓ Proposal → ✓ Preflight → ✓ Authorization → ● Publish",
            "published": "✓ Proposal → ✓ Preflight → ✓ Authorization → ✓ Publish",
            "cancelled": "✓ Proposal → – Preflight → – Authorization → – Publish",
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.assertIn(expected, self.render(status))
        self.assertIn("✗ Preflight", self.render("failed"))
        self.assertIn("✓ Authorization → ✗ Publish", self.render("failed", authorized_by="operator:local"))

    def test_stage_markup_is_escaped(self):
        rendered = _publish_stages({"publish_id": '"><script>', "status": "<b>"})
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<b>", rendered)


if __name__ == "__main__":
    unittest.main()
