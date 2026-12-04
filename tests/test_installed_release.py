"""GET /operations/release and the installed-release report (#189)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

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
from web_legacy_fixture import legacy_create_app as create_app
from virtuoso.git_command import GitConfigRefused, run_git_subprocess
from virtuoso.installed_release import installed_release_report

OLD = "a" * 40
NEW = "b" * 40


def git(repository: Path, *arguments: str) -> str:
    return run_git_subprocess(["-C", str(repository), *arguments]).stdout.strip()


class InstalledReleaseReportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "source-checkout"
        self.source.mkdir()
        git(self.source, "init", "-q")
        self.commits = []
        for index in range(3):
            (self.source / "file.txt").write_text(str(index), encoding="utf-8")
            git(self.source, "add", "file.txt")
            git(self.source, "commit", "-q", "-m", f"c{index}")
            self.commits.append(git(self.source, "rev-parse", "HEAD"))

    def tearDown(self):
        self.temporary.cleanup()

    def release(self, commit, *, source=None, name=None):
        directory = self.root / "prefix" / "releases" / (name or commit[:12])
        (directory / "app").mkdir(parents=True)
        (directory / "RELEASE.json").write_text(json.dumps({
            "schema_version": 1, "commit": commit, "version": commit[:12],
            "source": str(self.source if source is None else source),
            "built_at": "2026-12-01T10:00:00+00:00",
        }), encoding="utf-8")
        return directory / "app"

    def test_not_installed_when_running_from_a_checkout(self):
        report = installed_release_report(self.source)
        self.assertFalse(report["installed"])
        self.assertIsNone(report["commit"])

    def test_missing_or_invalid_release_record_reads_as_not_installed(self):
        app = self.release(self.commits[0])
        (app.parent / "RELEASE.json").write_text("{not json", encoding="utf-8")
        self.assertFalse(installed_release_report(app)["installed"])
        (app.parent / "RELEASE.json").write_text('["x"]', encoding="utf-8")
        self.assertFalse(installed_release_report(app)["installed"])
        (app.parent / "RELEASE.json").write_text('{"commit": "--upload-pack=x"}', encoding="utf-8")
        self.assertFalse(installed_release_report(app)["installed"])
        (app.parent / "RELEASE.json").unlink()
        self.assertFalse(installed_release_report(app)["installed"])

    def test_installed_behind_with_previous_and_no_paths(self):
        older = self.release(self.commits[0])
        newer = self.release(self.commits[1])
        prefix = self.root / "prefix"
        (prefix / "previous").symlink_to(older.parent)
        (prefix / "current").symlink_to(newer.parent)
        report = installed_release_report(newer)
        self.assertEqual(report["commit"], self.commits[1])
        self.assertEqual(report["version"], self.commits[1][:12])
        self.assertEqual(report["previous"], {"commit": self.commits[0], "version": self.commits[0][:12]})
        self.assertEqual(report["source_head"], self.commits[2])
        self.assertTrue(report["behind"])
        self.assertEqual(report["commits_behind"], 1)
        text = json.dumps(report)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("source-checkout", text)

    def test_installed_current_with_head(self):
        app = self.release(self.commits[2])
        report = installed_release_report(app)
        self.assertEqual(report["behind"], False)
        self.assertEqual(report["commits_behind"], 0)
        self.assertIsNone(report["previous"])

    def test_unreachable_source_leaves_comparison_unknown(self):
        app = self.release(self.commits[1], source=self.root / "gone")
        report = installed_release_report(app)
        self.assertTrue(report["installed"])
        self.assertIsNone(report["source_head"])
        self.assertIsNone(report["behind"])

    def test_unknown_release_commit_keeps_head_but_no_count(self):
        app = self.release(NEW)
        report = installed_release_report(app)
        self.assertEqual(report["source_head"], self.commits[2])
        self.assertIsNone(report["behind"])

    def test_refused_git_config_leaves_comparison_unknown(self):
        app = self.release(self.commits[1])
        with mock.patch(
            "virtuoso.installed_release.run_git_subprocess", side_effect=GitConfigRefused("git_config_include")
        ):
            report = installed_release_report(app)
        self.assertTrue(report["installed"])
        self.assertIsNone(report["behind"])

    def test_dangling_previous_link_reads_as_none(self):
        app = self.release(self.commits[1])
        (self.root / "prefix" / "previous").symlink_to(self.root / "prefix" / "releases" / "missing")
        self.assertIsNone(installed_release_report(app)["previous"])


class OperationsReleaseEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def client(self, capabilities, principal_id="operator:reader"):
        reader = Principal(principal_id, PrincipalType.OPERATOR, "Reader", PrincipalSource.WEB, True)
        service = CoordinationService(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_registry=AgentRegistry.from_file(default_agent_config_path()),
            authorization=AuthorizationService(
                policy([(reader, ("reader",), ("*",))], {"reader": capabilities})
            ),
        )
        settings = Settings(
            repository_root=self.root,
            projects_root=self.root / "projects",
            agent_config=default_agent_config_path(),
            plugin_root=self.root / "plugins",
            web_principal=principal_id,
        )
        return TestClient(create_app(settings=settings, service=service))

    def test_repo_run_daemon_gets_explicit_not_installed_answer(self):
        response = self.client(["observability.read"]).get("/operations/release")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["installed"])
        self.assertNotIn(str(self.root), response.text)

    def test_installed_release_is_reported(self):
        report = {"installed": True, "commit": OLD, "version": OLD[:12], "behind": True}
        with mock.patch("virtuoso.gateways.web.installed_release_report", return_value=report):
            response = self.client(["observability.read"]).get("/operations/release")
        self.assertEqual(response.json(), report)

    def test_without_observability_read_is_forbidden(self):
        response = self.client(["task.read"]).get("/operations/release")
        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()
