import json
import asyncio
import inspect
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException
from fastapi.testclient import TestClient

from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.bootstrap import create_service
from virtuoso.configuration import Settings
from virtuoso.core.authorization import (
    AuthorizationDenied,
    AuthorizationService,
    Capability,
    Principal,
    PrincipalGrant,
    PrincipalSource,
    PrincipalType,
    StaticAuthorizationPolicy,
)
from virtuoso.core.task_service import CoordinationService
from virtuoso.core.models import ReviewRecord
from virtuoso.gateways.identity import (
    ConfiguredWebPrincipalResolver,
    TelegramPrincipalResolver,
)
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.storage.audit import read_audit_log
from virtuoso.storage.authorization_policy import (
    AuthorizationConfigurationError,
    load_authorization_policy,
)
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def policy(principals, roles):
    grants = {
        principal.principal_id: PrincipalGrant(
            principal, tuple(selected_roles), frozenset(projects)
        )
        for principal, selected_roles, projects in principals
    }
    return StaticAuthorizationPolicy(
        schema_version=1,
        roles={
            name: frozenset(Capability(item) for item in capabilities)
            for name, capabilities in roles.items()
        },
        grants=grants,
        policy_id="test-policy-v1",
    )


class AuthorizationModelTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, payload, name="authorization.json"):
        path = self.root / name
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def valid_payload(self):
        return {
            "schema_version": 1,
            "roles": {
                "viewer": ["task.read"],
                "reviewer": ["review.decide"],
                "publisher": ["publish.execute"],
                "admin": ["task.read", "review.decide", "publish.execute"],
                "coding-agent": ["code.execute", "review.suggest"],
            },
            "principals": {
                "operator:reviewer": {
                    "principal_type": "operator",
                    "source": "cli",
                    "display_name": "Reviewer",
                    "roles": ["viewer", "reviewer"],
                    "projects": ["project-a"],
                },
                "operator:publisher": {
                    "principal_type": "operator",
                    "source": "cli",
                    "display_name": "Publisher",
                    "roles": ["viewer", "publisher"],
                    "projects": ["project-a"],
                },
                "operator:admin": {
                    "principal_type": "operator",
                    "source": "cli",
                    "display_name": "Admin",
                    "roles": ["admin"],
                    "projects": ["*"],
                },
                "agent:codex": {
                    "principal_type": "agent",
                    "source": "agent",
                    "display_name": "Codex",
                    "roles": ["coding-agent"],
                    "projects": ["project-a"],
                },
            },
        }

    def test_role_mapping_project_scope_and_separation(self):
        authorization = AuthorizationService(
            load_authorization_policy(self.write(self.valid_payload()))
        )
        reviewer = authorization.resolve_principal("operator:reviewer")
        publisher = authorization.resolve_principal("operator:publisher")
        admin = authorization.resolve_principal("operator:admin")

        self.assertTrue(
            authorization.authorize(
                reviewer, Capability.REVIEW_DECIDE, "project-a"
            ).allowed
        )
        self.assertFalse(
            authorization.authorize(
                reviewer, Capability.PUBLISH_EXECUTE, "project-a"
            ).allowed
        )
        self.assertTrue(
            authorization.authorize(
                publisher, Capability.PUBLISH_EXECUTE, "project-a"
            ).allowed
        )
        self.assertFalse(
            authorization.authorize(
                publisher, Capability.REVIEW_DECIDE, "project-a"
            ).allowed
        )
        self.assertFalse(
            authorization.authorize(
                reviewer, Capability.REVIEW_DECIDE, "project-b"
            ).allowed
        )
        self.assertTrue(
            authorization.authorize(
                admin, Capability.PUBLISH_EXECUTE, "project-b"
            ).allowed
        )

    def test_config_typos_duplicates_and_invalid_scopes_fail_closed(self):
        cases = {
            "missing-version": {"roles": {}, "principals": {}},
            "unknown-capability": {
                **self.valid_payload(),
                "roles": {"broken": ["publish.excute"]},
            },
            "empty-role": {
                **self.valid_payload(),
                "roles": {"broken": []},
            },
            "unknown-role": {
                **self.valid_payload(),
                "principals": {
                    "operator:test": {
                        "principal_type": "operator",
                        "source": "cli",
                        "display_name": "Test",
                        "roles": ["missing"],
                        "projects": ["*"],
                    }
                },
            },
            "wildcard-mix": {
                **self.valid_payload(),
                "principals": {
                    "operator:test": {
                        "principal_type": "operator",
                        "source": "cli",
                        "display_name": "Test",
                        "roles": ["viewer"],
                        "projects": ["*", "project-a"],
                    }
                },
            },
            "invalid-principal": {
                **self.valid_payload(),
                "principals": {
                    "not-a-principal": {
                        "principal_type": "operator",
                        "source": "cli",
                        "display_name": "Test",
                        "roles": ["viewer"],
                        "projects": ["*"],
                    }
                },
            },
        }
        for name, payload in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(AuthorizationConfigurationError):
                    load_authorization_policy(self.write(payload, f"{name}.json"))

        duplicate = (
            '{"schema_version":1,"roles":{"viewer":["task.read"],'
            '"viewer":["task.read"]},"principals":{"operator:test":{'
            '"principal_type":"operator","source":"cli",'
            '"display_name":"Test","roles":["viewer"],"projects":["*"]}}}'
        )
        with self.assertRaises(AuthorizationConfigurationError):
            load_authorization_policy(self.write(duplicate, "duplicate.json"))

    def test_agent_is_denied_operator_decisions_even_if_policy_is_misconfigured(self):
        agent = Principal(
            "agent:codex", PrincipalType.AGENT, "Codex",
            PrincipalSource.AGENT, True,
        )
        authorization = AuthorizationService(policy(
            [(agent, ("bad-agent",), ("*",))],
            {"bad-agent": ["code.execute", "review.decide", "publish.execute"]},
        ))
        self.assertTrue(
            authorization.authorize(agent, Capability.CODE_EXECUTE, "project-a").allowed
        )
        self.assertEqual(
            authorization.authorize(
                agent, Capability.REVIEW_DECIDE, "project-a"
            ).reason,
            "agent_capability_forbidden",
        )
        self.assertEqual(
            authorization.authorize(
                agent, Capability.PUBLISH_EXECUTE, "project-a"
            ).reason,
            "agent_capability_forbidden",
        )

    def test_project_denial_is_audited_once_and_does_not_mutate_task(self):
        principal = Principal(
            "operator:scoped", PrincipalType.OPERATOR, "Scoped Operator",
            PrincipalSource.CLI, True,
        )
        authorization = AuthorizationService(policy(
            [(principal, ("operator",), ("project-a",))],
            {"operator": ["task.cancel"]},
        ))
        projects = self.root / "projects"
        service = CoordinationService(
            repository_root=self.root,
            projects_root=projects,
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=authorization,
        )
        allowed = service.submit_task("allowed", project_name="project-a")
        submission = service.submit_task("work", project_name="project-b")
        project_b = ProjectStore.from_name(projects, "project-b")
        before = TaskStore(project_b).get_task(submission.task_id).state.status

        with self.assertRaises(AuthorizationDenied):
            service.cancel_task(
                "project-b", submission.task_id, principal=principal
            )

        after = TaskStore(project_b).get_task(submission.task_id).state.status
        self.assertEqual(after, before)
        denied = [
            item for item in read_audit_log(project_b.log_path)
            if item.get("event") == "authorization.denied"
        ]
        self.assertEqual(len(denied), 1)
        self.assertEqual(denied[0]["payload"]["principal_id"], "operator:scoped")
        self.assertEqual(denied[0]["payload"]["capability"], "task.cancel")
        TaskStore(
            ProjectStore.from_name(projects, "project-a")
        ).begin_run(allowed.task_id, allowed.agent)
        allowed_record = service.cancel_task(
            "project-a", allowed.task_id, principal=principal
        )
        self.assertEqual(allowed_record.state.status.value, "cancel_requested")

    def test_web_resolver_is_server_side_and_spoofed_form_stays_denied(self):
        viewer = Principal(
            "operator:viewer", PrincipalType.OPERATOR, "Viewer",
            PrincipalSource.WEB, True,
        )
        authorization = AuthorizationService(policy(
            [(viewer, ("viewer",), ("*",))],
            {"viewer": ["task.read", "supervisor.read", "issues.read"]},
        ))
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=authorization,
        )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="operator:viewer",
        )
        app = create_app(settings=settings, service=service)
        self.assertEqual(
            ConfiguredWebPrincipalResolver(
                authorization, "operator:viewer"
            ).resolve().principal_id,
            "operator:viewer",
        )
        upload = next(
            route.endpoint for route in app.routes
            if route.path == "/upload" and "POST" in route.methods
        )
        self.assertNotIn("principal_id", inspect.signature(upload).parameters)
        with self.assertRaises(TypeError):
            asyncio.run(upload(
                selected_project=None,
                description="spoof",
                agent=service.agent_registry.default_agent,
                file=None,
                principal_id="operator:admin",
            ))
        with self.assertRaises(HTTPException) as denied:
            asyncio.run(upload(
                selected_project=None,
                description="denied",
                agent=service.agent_registry.default_agent,
                file=None,
            ))
        self.assertEqual(denied.exception.status_code, 403)
        self.assertEqual(service.list_tasks(), [])

    def test_web_maintenance_by_non_operator_principal_is_403_not_500(self):
        service_principal = Principal(
            "service:maintainer", PrincipalType.SERVICE, "Maintainer",
            PrincipalSource.SYSTEM, True,
        )
        authorization = AuthorizationService(policy(
            [(service_principal, ("maintainer",), ("*",))],
            {"maintainer": ["observability.read", "operations.maintenance"]},
        ))
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=authorization,
        )
        with self.assertRaises(AuthorizationDenied) as denied:
            service.set_maintenance_state(True, "overreach", principal=service_principal)
        self.assertEqual(denied.exception.decision.reason, "maintenance_requires_human_operator")
        self.assertFalse(denied.exception.decision.allowed)
        settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal="service:maintainer",
        )
        client = TestClient(
            create_app(settings=settings, service=service),
            raise_server_exceptions=False,
        )
        response = client.post(
            "/operations/pilot/maintenance",
            data={"enabled": "true", "confirm": "enter_maintenance", "reason": "overreach"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(service.get_maintenance_state(principal=service_principal))

    def test_high_risk_service_signatures_require_principal(self):
        for method in (
            CoordinationService.snapshot_workspace,
            CoordinationService.revalidate_workspace,
            CoordinationService.review_task,
            CoordinationService.create_publish_proposal,
            CoordinationService.run_publish_preflight,
            CoordinationService.authorize_publish,
            CoordinationService.publish,
        ):
            with self.subTest(method=method.__name__):
                parameter = inspect.signature(method).parameters["principal"]
                self.assertIs(parameter.default, inspect.Parameter.empty)

    def test_legacy_reviewer_identity_remains_readable(self):
        record = ReviewRecord.from_dict({
            "schema_version": 1,
            "review_id": "review_" + "a" * 32,
            "task_id": "task_" + "b" * 32,
            "workspace_id": "workspace_" + "c" * 32,
            "workspace_generation": 1,
            "status": "accepted",
            "reviewer_type": "operator",
            "reviewer": "web-operator",
            "created_at": "2026-08-12T00:00:00+00:00",
        })
        self.assertEqual(record.reviewer, "web-operator")

    def test_telegram_identity_and_external_web_safe_default(self):
        payload = self.valid_payload()
        payload["principals"]["telegram:42"] = {
            "principal_type": "operator",
            "source": "telegram",
            "display_name": "Telegram Operator",
            "roles": ["viewer"],
            "projects": ["project-a"],
        }
        authorization = AuthorizationService(
            load_authorization_policy(self.write(payload, "telegram.json"))
        )
        self.assertEqual(
            TelegramPrincipalResolver(authorization).resolve(42).principal_id,
            "telegram:42",
        )
        unknown = TelegramPrincipalResolver(authorization).resolve(99)
        self.assertEqual(unknown.principal_id, "telegram:99")
        self.assertFalse(
            authorization.authorize(
                unknown, Capability.TASK_READ, "project-a"
            ).allowed
        )

        settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "external-projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_host="0.0.0.0",
            allow_external_web=True,
        )
        service = create_service(settings, auto_vcs=False)
        web = service.authorization.resolve_principal("operator:local")
        self.assertFalse(
            service.can(web, Capability.REVIEW_DECIDE, "project-a")
        )
        self.assertFalse(
            service.can(web, Capability.PUBLISH_EXECUTE, "project-a")
        )


if __name__ == "__main__":
    unittest.main()
