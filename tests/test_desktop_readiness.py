"""Issue #98: honest readiness on the desktop host (ADR 0032, ADR 0033)."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from web_legacy_fixture import legacy_create_app
from virtuoso.bootstrap import create_service
from virtuoso.configuration import ConfigurationError, Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    Principal,
    PrincipalSource,
    PrincipalType,
)
from virtuoso.storage.runtime import RuntimeStore
from virtuoso.pilot_operations import PilotCheckStatus, validate_pilot_configuration


def _baseline_check(values):
    report = validate_pilot_configuration(Settings.from_environment(values))
    return next(check for check in report.checks if check.name == "agent_policy_baseline")


class AgentPolicyBaselineCheckTests(unittest.TestCase):
    def test_pilot_baseline_passes_under_any_profile(self):
        for profile in ("pilot", "desktop"):
            with self.subTest(profile=profile):
                check = _baseline_check({
                    "VIRTUOSO_AGENT_POLICY_BASELINE": "pilot",
                    "VIRTUOSO_DEPLOYMENT_PROFILE": profile,
                })
                self.assertEqual(check.status, PilotCheckStatus.PASS)

    def test_desktop_baseline_on_desktop_profile_warns(self):
        check = _baseline_check({
            "VIRTUOSO_AGENT_POLICY_BASELINE": "desktop",
            "VIRTUOSO_DEPLOYMENT_PROFILE": "desktop",
        })
        self.assertEqual(check.status, PilotCheckStatus.WARN)
        self.assertIn("ADR 0032", check.summary)

    def test_desktop_baseline_without_desktop_profile_still_fails(self):
        for values in (
            {"VIRTUOSO_AGENT_POLICY_BASELINE": "desktop"},
            {"VIRTUOSO_AGENT_POLICY_BASELINE": "desktop", "VIRTUOSO_DEPLOYMENT_PROFILE": "pilot"},
        ):
            with self.subTest(values=values):
                self.assertEqual(_baseline_check(values).status, PilotCheckStatus.FAIL)


class DeploymentProfileSettingTests(unittest.TestCase):
    def test_profile_defaults_to_pilot(self):
        self.assertEqual(Settings.from_environment({}).deployment_profile, "pilot")

    def test_desktop_profile_is_accepted(self):
        settings = Settings.from_environment({"VIRTUOSO_DEPLOYMENT_PROFILE": "Desktop"})
        self.assertEqual(settings.deployment_profile, "desktop")
        self.assertEqual(settings.sanitized_summary()["deployment_profile"], "desktop")

    def test_unknown_profile_fails_closed(self):
        with self.assertRaisesRegex(ConfigurationError, "VIRTUOSO_DEPLOYMENT_PROFILE"):
            Settings.from_environment({"VIRTUOSO_DEPLOYMENT_PROFILE": "laptop"})


class RuntimeIssueResolutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = RuntimeStore(Path(self.temporary.name))
        self.issue = self.store.record_issue(
            project="demo", path=".virtuoso/projects/demo/outbox",
            record_type="event_delivery", error="Timed out waiting for lock",
        )

    def test_resolve_marks_issue_without_deleting_it(self):
        resolved = self.store.resolve_issue(
            self.issue["issue_id"], resolved_by="operator", reason="event delivered; lock gone",
        )
        self.assertEqual(resolved["resolved_by"], "operator")
        self.assertEqual(resolved["resolution_reason"], "event delivered; lock gone")
        self.assertTrue(resolved["resolved_at"])
        issues = self.store.read_issues()
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["issue_id"], self.issue["issue_id"])
        self.assertEqual(issues[0]["error"], "Timed out waiting for lock")
        self.assertEqual(self.store.read_open_issues(), [])

    def test_recurrence_reopens_a_resolved_issue(self):
        self.store.resolve_issue(self.issue["issue_id"], resolved_by="operator", reason="stale")
        again = self.store.record_issue(
            project="demo", path=".virtuoso/projects/demo/outbox",
            record_type="event_delivery", error="Timed out again",
        )
        self.assertEqual(again["issue_id"], self.issue["issue_id"])
        self.assertNotIn("resolved_at", again)
        self.assertEqual([item["issue_id"] for item in self.store.read_open_issues()], [self.issue["issue_id"]])

    def test_unknown_issue_and_empty_reason_are_refused(self):
        with self.assertRaises(KeyError):
            self.store.resolve_issue("issue_missing", resolved_by="operator", reason="x")
        with self.assertRaises(ValueError):
            self.store.resolve_issue(self.issue["issue_id"], resolved_by="operator", reason="  ")


class RuntimeIssueResolveServiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        settings = Settings.from_environment({"VIRTUOSO_PROJECTS_ROOT": self.temporary.name})
        self.service = create_service(settings, auto_vcs=False)
        self.operator = self.service.authorization.resolve_principal(settings.web_principal)
        self.service.ensure_project("demo")
        self.issue = self.service.runtime.record_issue(
            project="demo", path=".virtuoso/projects/demo/outbox",
            record_type="event_delivery", error="Timed out waiting for lock",
        )

    def _quarantine_status(self):
        health = self.service.observability_service.system_health(principal=self.operator)
        return next(check.status for check in health.checks if check.name == "quarantine")

    def test_resolving_a_stale_issue_clears_the_quarantine_health_check(self):
        self.assertEqual(self._quarantine_status(), "attention")
        result = self.service.resolve_runtime_issue(
            self.issue["issue_id"], principal=self.operator, reason="event delivered; lock gone",
        )
        self.assertEqual(result["resolved_by"], self.operator.principal_id)
        self.assertEqual(self._quarantine_status(), "pass")
        events = [item for item in self.service.runtime.read_events() if item.get("event") == "runtime.issue_resolved"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["issue_id"], self.issue["issue_id"])
        self.assertEqual(events[0]["payload"]["reason"], "event delivered; lock gone")

    def test_resolve_requires_capability_and_reason(self):
        agent = Principal("agent:worker", PrincipalType.AGENT, "Worker", PrincipalSource.AGENT, True)
        with self.assertRaises(AuthorizationDenied):
            self.service.resolve_runtime_issue(self.issue["issue_id"], principal=agent, reason="x")
        with self.assertRaises(ValueError):
            self.service.resolve_runtime_issue(self.issue["issue_id"], principal=self.operator, reason=" ")
        self.assertEqual(self._quarantine_status(), "attention")

    def test_artifact_issues_keep_their_own_acknowledge_flow(self):
        artifact = self.service.runtime.record_issue(
            project="demo", path=".virtuoso/projects/demo/artifacts/x",
            record_type="artifact_hash_mismatch", error="hash differs",
        )
        with self.assertRaisesRegex(ValueError, "Artifact quarantine"):
            self.service.resolve_runtime_issue(artifact["issue_id"], principal=self.operator, reason="x")

    def test_unknown_issue_is_refused(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            self.service.resolve_runtime_issue("issue_missing", principal=self.operator, reason="x")


class RuntimeIssueResolveRouteTests(RuntimeIssueResolveServiceTests):
    def setUp(self):
        super().setUp()
        settings = Settings.from_environment({"VIRTUOSO_PROJECTS_ROOT": self.temporary.name})
        self.client = TestClient(legacy_create_app(settings=settings, service=self.service))

    def test_route_resolves_and_returns_the_record(self):
        response = self.client.post(
            f"/issues/{self.issue['issue_id']}/resolve", data={"reason": "event delivered; lock gone"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["issue_id"], self.issue["issue_id"])
        self.assertEqual(self._quarantine_status(), "pass")

    def test_route_maps_unknown_issue_to_404(self):
        response = self.client.post("/issues/issue_missing/resolve", data={"reason": "x"})
        self.assertEqual(response.status_code, 404, response.text)

    def test_route_maps_authorization_denied_to_403(self):
        with mock.patch.object(
            self.service, "resolve_runtime_issue", side_effect=AuthorizationDenied(mock.Mock()),
        ):
            response = self.client.post(f"/issues/{self.issue['issue_id']}/resolve", data={"reason": "x"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self._quarantine_status(), "attention")


if __name__ == "__main__":
    unittest.main()
