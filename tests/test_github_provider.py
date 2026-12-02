"""GhCliPullRequestProvider against a scripted process runner.

No ``gh`` binary, network or credentials are used: every command the provider
issues is answered by ``ScriptedRunner`` and recorded for assertions.
"""

import json
import unittest
from types import SimpleNamespace

from virtuoso.core.remote_delivery import RemotePullRequestState
from virtuoso.remote.github import GhCliPullRequestProvider


def ok(stdout=""):
    return SimpleNamespace(success=True, stdout=stdout, stderr="", error_type=None)


def failed(stderr="", error_type=None):
    return SimpleNamespace(success=False, stdout="", stderr=stderr, error_type=error_type)


def pr(number=7, state="OPEN", head="feature", base="main", checks=None, merge="CLEAN",
       review="APPROVED"):
    return {
        "number": number, "url": f"https://github.com/acme/demo/pull/{number}",
        "state": state, "headRefName": head, "baseRefName": base,
        "mergeStateStatus": merge, "statusCheckRollup": checks, "reviewDecision": review,
    }


class ScriptedRunner:
    """Answers by the first gh subcommand words; records every call."""

    def __init__(self, responses=None):
        self.responses = dict(responses or {})
        self.calls = []

    def run(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        arguments = list(argv[1:])
        for key in (tuple(arguments[:3]), tuple(arguments[:2]), tuple(arguments[:1])):
            if key in self.responses:
                value = self.responses[key]
                return value(arguments) if callable(value) else value
        return ok()


def provider(runner, executable="/usr/bin/gh"):
    return GhCliPullRequestProvider(process_runner=runner, executable=executable,
                                    timeout_seconds=5)


class ContractTests(unittest.TestCase):
    def test_no_executable_is_unavailable_without_running_anything(self):
        runner = ScriptedRunner()
        gh = GhCliPullRequestProvider(process_runner=runner, executable=None)
        gh.executable = None
        result = gh.verify_contract("github.com")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_provider_unavailable")
        self.assertEqual(runner.calls, [])

    def test_contract_probe_failure(self):
        runner = ScriptedRunner({("pr", "list", "--help"): failed("unknown command")})
        result = provider(runner).verify_contract("github.com")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_provider_contract_unavailable")

    def test_auth_failure_reports_unavailable_credentials(self):
        runner = ScriptedRunner({("auth", "status"): failed("You are not logged into any GitHub hosts. To log in, run: gh auth login")})
        result = provider(runner).verify_contract("github.com")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_auth_unavailable")
        self.assertEqual(result.credential_state, "unavailable")

    def test_verified_host_is_cached(self):
        runner = ScriptedRunner()
        gh = provider(runner)
        self.assertTrue(gh.verify_contract("github.com").success)
        first = len(runner.calls)
        self.assertEqual(first, 5)
        self.assertEqual(runner.calls[-1][0][1:], ["auth", "status", "--hostname", "github.com"])
        self.assertTrue(gh.verify_contract("github.com").success)
        self.assertEqual(len(runner.calls), first)

    def test_run_passes_bounded_output_and_timeout(self):
        runner = ScriptedRunner()
        provider(runner).verify_contract("github.com")
        argv, kwargs = runner.calls[0]
        self.assertEqual(argv, ["/usr/bin/gh", "--version"])
        self.assertEqual(kwargs["actor"], "github-pr-provider")
        self.assertEqual(kwargs["timeout_seconds"], 5)
        self.assertEqual(kwargs["max_stdout_bytes"], 256 * 1024)
        self.assertEqual(kwargs["max_stderr_bytes"], 32 * 1024)


class FindAndCreateTests(unittest.TestCase):
    def test_find_selects_only_the_exact_branch_pair(self):
        listing = [pr(7), pr(8, head="other"), pr(9, base="develop"), "not-a-dict"]
        runner = ScriptedRunner({("pr", "list", "--repo"): ok(json.dumps(listing))})
        result = provider(runner).find_pull_requests("github.com/acme/demo", "feature", "main")
        self.assertTrue(result.success)
        self.assertEqual([p.number for p in result.pull_requests], [7])
        value = result.pull_requests[0]
        self.assertEqual(value.state, RemotePullRequestState.OPEN)
        self.assertEqual(value.mergeability, "clean")
        self.assertEqual(value.review_state, "approved")
        self.assertEqual(value.checks_state, "unknown")
        argv = runner.calls[-1][0]
        self.assertEqual(argv[argv.index("--head") + 1], "feature")
        self.assertEqual(argv[argv.index("--base") + 1], "main")

    def test_find_stops_when_contract_fails(self):
        runner = ScriptedRunner({("--version",): failed(error_type="unavailable")})
        result = provider(runner).find_pull_requests("github.com/acme/demo", "feature", "main")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_provider_contract_unavailable")
        self.assertEqual(len(runner.calls), 1)

    def test_find_rejects_invalid_json_and_non_lists(self):
        for stdout in ("{not json", json.dumps({"number": 1}), None):
            with self.subTest(stdout=stdout):
                runner = ScriptedRunner({("pr", "list", "--repo"): ok(stdout)})
                result = provider(runner).find_pull_requests("github.com/acme/demo", "f", "m")
                self.assertFalse(result.success)
                self.assertEqual(result.reason, "github_response_invalid")

    def test_find_rejects_entries_missing_required_fields(self):
        bad = pr()
        del bad["url"]
        runner = ScriptedRunner({("pr", "list", "--repo"): ok(json.dumps([bad]))})
        result = provider(runner).find_pull_requests("github.com/acme/demo", "feature", "main")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_response_invalid")

    def test_unknown_state_is_normalised(self):
        runner = ScriptedRunner({("pr", "list", "--repo"): ok(json.dumps([pr(state="DRAFTISH")]))})
        result = provider(runner).find_pull_requests("github.com/acme/demo", "feature", "main")
        self.assertEqual(result.pull_requests[0].state, RemotePullRequestState.UNKNOWN)

    def test_create_ignores_human_output_and_resolves_through_listing(self):
        runner = ScriptedRunner({
            ("pr", "create", "--repo"): ok("https://github.com/acme/demo/pull/999\n"),
            ("pr", "list", "--repo"): ok(json.dumps([pr(7)])),
        })
        result = provider(runner).create_pull_request(
            "github.com/acme/demo", "feature", "main", "Title", "Body")
        self.assertTrue(result.success)
        self.assertEqual([p.number for p in result.pull_requests], [7])
        create_call = next(c for c in runner.calls if c[0][1:4] == ["pr", "create", "--repo"])
        self.assertEqual(create_call[1]["timeout_seconds"], 60)
        self.assertIn("Title", create_call[0])
        self.assertIn("Body", create_call[0])

    def test_create_failure_is_classified(self):
        runner = ScriptedRunner({("pr", "create", "--repo"): failed("HTTP 403: Forbidden")})
        result = provider(runner).create_pull_request(
            "github.com/acme/demo", "feature", "main", "T", "B")
        self.assertFalse(result.success)
        self.assertEqual(result.reason, "github_permission_denied")

    def test_create_stops_when_contract_fails(self):
        runner = ScriptedRunner({("auth", "status"): failed("token expired")})
        result = provider(runner).create_pull_request(
            "github.com/acme/demo", "feature", "main", "T", "B")
        self.assertFalse(result.success)
        self.assertFalse(any(c[0][1:4] == ["pr", "create", "--repo"] for c in runner.calls))


class StatusTests(unittest.TestCase):
    def test_status_parses_a_single_object(self):
        checks = [{"conclusion": "SUCCESS"}, {"status": "COMPLETED"}]
        runner = ScriptedRunner({("pr", "view", "7"): ok(json.dumps(pr(checks=checks, state="MERGED")))})
        result = provider(runner).get_pull_request_status("github.com/acme/demo", 7)
        self.assertTrue(result.success)
        self.assertEqual(result.pull_requests[0].state, RemotePullRequestState.MERGED)
        self.assertEqual(result.pull_requests[0].checks_state, "success")

    def test_status_keeps_single_checks_with_safe_links(self):
        checks = [
            {"__typename": "CheckRun", "name": "unit tests", "workflowName": "CI",
             "status": "COMPLETED", "conclusion": "FAILURE",
             "detailsUrl": "https://github.com/acme/demo/actions/runs/1/job/2"},
            {"__typename": "StatusContext", "context": "deploy/preview", "state": "PENDING",
             "targetUrl": "https://ci.example.com/build/9"},
            {"name": "lint\x1b[31m\nbad", "status": "IN_PROGRESS", "conclusion": "",
             "detailsUrl": "http://github.com/acme/demo/actions/runs/3"},
            {"name": "", "conclusion": "SUCCESS"},
            {"name": "odd", "conclusion": "ÇOK GARİP"},
            "not-a-dict",
        ]
        runner = ScriptedRunner({("pr", "view", "7"): ok(json.dumps(pr(checks=checks)))})
        result = provider(runner).get_pull_request_status("github.com/acme/demo", 7)
        self.assertTrue(result.success)
        values = result.pull_requests[0].checks
        self.assertEqual([item.name for item in values],
                         ["unit tests", "deploy/preview", "lint [31m bad", "odd"])
        unit, deploy, lint, odd = values
        self.assertEqual((unit.outcome, unit.state, unit.workflow), ("failure", "failure", "CI"))
        self.assertEqual(unit.url, "https://github.com/acme/demo/actions/runs/1/job/2")
        self.assertEqual((deploy.outcome, deploy.url), ("pending", None))
        self.assertEqual((lint.outcome, lint.state, lint.url), ("pending", "in_progress", None))
        self.assertEqual((odd.outcome, odd.state), ("unknown", ""))
        self.assertEqual(result.pull_requests[0].checks_state, "failure")
        self.assertEqual(result.pull_requests[0].to_dict()["checks"][0]["name"], "unit tests")

    def test_single_checks_are_bounded(self):
        from virtuoso.core.remote_delivery import CHECK_LIMIT, CHECK_TEXT_LIMIT
        many = [{"name": "n" * 500, "conclusion": "SUCCESS"} for _ in range(CHECK_LIMIT + 9)]
        values = GhCliPullRequestProvider._check_details(many, "github.com")
        self.assertEqual(len(values), CHECK_LIMIT)
        self.assertEqual(len(values[0].name), CHECK_TEXT_LIMIT)
        self.assertEqual(GhCliPullRequestProvider._check_details(None, "github.com"), ())
        no_host = GhCliPullRequestProvider._check_details(
            [{"name": "x", "detailsUrl": "https://github.com/a"}], "")
        self.assertIsNone(no_host[0].url)

    def test_status_failure_and_invalid_json(self):
        runner = ScriptedRunner({("pr", "view", "7"): failed("API rate limit exceeded")})
        self.assertEqual(provider(runner).get_pull_request_status("github.com/a/b", 7).reason,
                         "github_rate_limited")
        runner = ScriptedRunner({("pr", "view", "7"): ok("<html>")})
        self.assertEqual(provider(runner).get_pull_request_status("github.com/a/b", 7).reason,
                         "github_response_invalid")

    def test_status_stops_when_contract_fails(self):
        gh = GhCliPullRequestProvider(process_runner=ScriptedRunner(), executable=None)
        gh.executable = None
        self.assertEqual(gh.get_pull_request_status("github.com/a/b", 7).reason,
                         "github_provider_unavailable")


class ClassificationTests(unittest.TestCase):
    def test_checks_rollup(self):
        checks = GhCliPullRequestProvider._checks
        self.assertEqual(checks(None), "unknown")
        self.assertEqual(checks([]), "unknown")
        self.assertEqual(checks([{"conclusion": "SUCCESS"}, {"conclusion": "FAILURE"}]), "failure")
        self.assertEqual(checks([{"conclusion": "SUCCESS"}, {"status": "IN_PROGRESS"}]), "pending")
        self.assertEqual(checks([{"conclusion": "SKIPPED"}, {"state": "NEUTRAL"}]), "success")
        self.assertEqual(checks([{"conclusion": "STALE"}]), "unknown")
        self.assertEqual(checks(["x"]), "unknown")

    def test_error_classification(self):
        error = GhCliPullRequestProvider._error
        self.assertEqual(error(failed(error_type="timeout")), "github_provider_unavailable")
        self.assertEqual(error(failed("gh auth login required")), "github_auth_unavailable")
        self.assertEqual(error(failed("permission denied")), "github_permission_denied")
        self.assertEqual(error(failed("HTTP 429")), "github_rate_limited")
        self.assertEqual(error(failed("something else")), "github_provider_failed")
        self.assertEqual(error(failed(None)), "github_provider_failed")


if __name__ == "__main__":
    unittest.main()
