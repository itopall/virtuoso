"""Telegram command handlers: usage, not-found, denial and error replies.

The handlers run against a fake update/context and a MagicMock service, so
no bot token, network, projects root or model is used. The principal
resolver is patched; authorization outcomes are driven through the fake
service raising AuthorizationDenied.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from virtuoso.core.authorization import AuthorizationDenied
from virtuoso.core.workspaces import WorkspaceError
from virtuoso.gateways import telegram
from virtuoso.storage.review_store import InvalidReviewTransition
from virtuoso.storage.task_store import InvalidTaskTransition, TaskNotFoundError


OPERATOR = 4242


def denied():
    return AuthorizationDenied(mock.Mock(name="decision"))


def task_record(task_id="task_1", project="demo", **detail):
    state = SimpleNamespace(id=task_id, project=project,
                            status=SimpleNamespace(value="queued"))
    payload = {"id": task_id, "project": project, **detail}
    return SimpleNamespace(state=state, to_dict=lambda: dict(payload))


class HandlerHarness(unittest.TestCase):
    def setUp(self):
        self.service = mock.MagicMock(name="service")
        self.service.can.return_value = True
        self.service.get_read_only_report.return_value = None
        self.settings = SimpleNamespace(allowed_user_id=OPERATOR, telegram_default_agent="codex")
        self.bot_data = {"settings": self.settings, "coordination": self.service}
        patcher = mock.patch.object(telegram, "_principal", return_value=mock.sentinel.principal)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_handler(self, handler, *args, user=OPERATOR, message=None, **message_fields):
        message = message or SimpleNamespace(
            reply_text=mock.AsyncMock(), caption=None, text=None, photo=None, document=None,
        )
        for key, value in message_fields.items():
            setattr(message, key, value)
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=user) if user is not None else None,
            message=message,
        )
        context = SimpleNamespace(args=list(args),
                                  application=SimpleNamespace(bot_data=self.bot_data))
        asyncio.run(handler(update, context))
        return [call.args[0] for call in message.reply_text.await_args_list]

    def assertReplies(self, replies, *fragments):
        self.assertEqual(len(replies), 1, replies)
        for fragment in fragments:
            self.assertIn(fragment, replies[0])


class AuthorizationAndUsageTests(HandlerHarness):
    def test_unauthorized_user_gets_no_reply(self):
        for handler in (telegram.start, telegram.status, telegram.tasks, telegram.issues):
            with self.subTest(handler=handler.__name__):
                self.assertEqual(self.run_handler(handler, user=OPERATOR + 1), [])
                self.assertEqual(self.run_handler(handler, user=None), [])

    def test_start_lists_commands(self):
        self.assertReplies(self.run_handler(telegram.start), "Virtuoso AI Orchestrator Online", "/tasks")

    def test_commands_without_arguments_print_usage(self):
        cases = {
            telegram.observe_task: "/observe <task_id>",
            telegram.remote_status: "/remote <task_id>",
            telegram.review_task: "/review <task_id>",
            telegram.publish_status: "/publishstatus <task_id>",
            telegram.cleanup_status: "/cleanupstatus <project>",
            telegram.plan_status: "/planstatus <goal-id>",
            telegram.plan_publish_status: "/planpublishstatus <goal-id>",
            telegram.snapshot_task: "/snapshot <task_id>",
            telegram.cancel_task: "/cancel <task_id>",
            telegram.retry_task: "/retry <task_id>",
            telegram.resume_task: "/resume <task_id>",
            telegram.accept_review: "/accept <task_id> [reason]",
            telegram.rework_review: "/rework <task_id> <reason>",
            telegram.reject_review: "/reject <task_id> <reason>",
        }
        for handler, usage in cases.items():
            with self.subTest(handler=handler.__name__):
                self.assertReplies(self.run_handler(handler), usage)
        self.service.find_task.assert_not_called()

    # --- #62: /accept help and usage show the optional reason -------------
    def test_start_help_shows_accept_optional_reason(self):
        self.assertReplies(self.run_handler(telegram.start),
                           "/accept <task_id> [reason]", "2000")

    def test_accept_usage_mentions_optional_reason_limit(self):
        replies = self.run_handler(telegram.accept_review)
        self.assertReplies(replies, "/accept <task_id> [reason]", "2000")
        self.assertNotIn("/accepted", replies[0])
        self.service.find_task.assert_not_called()

    def test_accept_forwards_multiword_reason(self):
        self.service.find_task.return_value = task_record()
        self.service.review_task.return_value = SimpleNamespace(
            review_id="review_1", status=SimpleNamespace(value="accepted"))
        self.assertReplies(self.run_handler(telegram.accept_review, "task_1", "gerekçe", "metni"),
                           "review_1")
        call = self.service.review_task.call_args
        self.assertEqual(call.args[2], "accepted")
        self.assertEqual(call.kwargs["reason"], "gerekçe metni")

    def test_accept_without_reason_forwards_none(self):
        self.service.find_task.return_value = task_record()
        self.service.review_task.return_value = SimpleNamespace(
            review_id="review_1", status=SimpleNamespace(value="accepted"))
        replies = self.run_handler(telegram.accept_review, "task_1")
        self.assertReplies(replies, "review_1")
        self.assertNotIn("Kullanım", replies[0])
        self.assertIsNone(self.service.review_task.call_args.kwargs["reason"])

    def test_accept_over_limit_reason_is_passed_through_and_error_reported(self):
        self.service.find_task.return_value = task_record()
        self.service.review_task.side_effect = ValueError("Review reason exceeds 2000 characters")
        long_reason = "x" * 2001
        replies = self.run_handler(telegram.accept_review, "task_1", long_reason)
        self.assertReplies(replies, "Review uygulanamadı", "2000")
        self.assertEqual(self.service.review_task.call_args.kwargs["reason"], long_reason)

    def test_rework_with_task_but_no_reason_prints_usage(self):
        self.assertReplies(self.run_handler(telegram.rework_review, "task_1"), "<reason>")

    # --- #64: review usage texts are explicit, not derived from the decision --
    def test_rework_usage_text_is_exact(self):
        for args in ((), ("task_1",)):
            with self.subTest(args=args):
                replies = self.run_handler(telegram.rework_review, *args)
                self.assertEqual(replies, ["Kullanım: /rework <task_id> <reason>"])
        self.service.find_task.assert_not_called()

    def test_reject_usage_text_is_exact(self):
        for args in ((), ("task_1",)):
            with self.subTest(args=args):
                replies = self.run_handler(telegram.reject_review, *args)
                self.assertEqual(replies, ["Kullanım: /reject <task_id> <reason>"])
                self.assertNotIn("/rejected", replies[0])
        self.service.find_task.assert_not_called()

    def test_accept_usage_text_is_exact(self):
        self.assertEqual(
            self.run_handler(telegram.accept_review),
            ["Kullanım: /accept <task_id> [reason]\n"
             "Gerekçe isteğe bağlı, en fazla 2000 karakter."],
        )
        self.service.find_task.assert_not_called()

    def test_denied_authorization_replies_with_denial(self):
        self.service.find_task.return_value = task_record()
        self.service.require_capability.side_effect = denied()
        for handler, args in ((telegram.status, ("task_1",)), (telegram.tasks, ()),
                              (telegram.review_task, ("task_1",)),
                              (telegram.publish_status, ("task_1",)),
                              (telegram.supervisor_status, ()), (telegram.issues, ()),
                              (telegram.set_project, ("Demo",))):
            with self.subTest(handler=handler.__name__):
                self.assertReplies(self.run_handler(handler, *args), "yetkiniz yok")

    def test_denial_without_message_sends_nothing(self):
        asyncio.run(telegram._deny(SimpleNamespace(message=None)))


class NotFoundAndErrorTests(HandlerHarness):
    def test_task_not_found_replies(self):
        self.service.find_task.side_effect = TaskNotFoundError("task_x")
        cases = {
            telegram.status: "Task bulunamadı", telegram.review_task: "Task bulunamadı",
            telegram.publish_status: "Task bulunamadı", telegram.snapshot_task: "Task bulunamadı",
            telegram.cancel_task: "Task bulunamadı", telegram.accept_review: "Task bulunamadı",
            telegram.observe_task: "observability kaydı bulunamadı",
            telegram.remote_status: "Remote delivery kaydı bulunamadı",
        }
        for handler, text in cases.items():
            with self.subTest(handler=handler.__name__):
                self.assertReplies(self.run_handler(handler, "task_x"), text)

    def test_snapshot_errors_are_reported(self):
        self.service.find_task.return_value = task_record(workspace={"workspace_id": "ws_1"})
        for error in (ValueError("bad"), WorkspaceError("dirty", error_type="dirty"),
                      InvalidReviewTransition("late")):
            with self.subTest(error=type(error).__name__):
                self.service.snapshot_workspace.side_effect = error
                self.assertReplies(self.run_handler(telegram.snapshot_task, "task_1"),
                                   "Snapshot uygulanamadı")

    def test_snapshot_success(self):
        self.service.find_task.return_value = task_record()
        self.service.snapshot_workspace.return_value = SimpleNamespace(commit="a" * 40, created=True)
        self.assertReplies(self.run_handler(telegram.snapshot_task, "task_1"), "aaaaaaaaaaaa", "created")
        self.assertEqual(self.service.snapshot_workspace.call_args.args[1], "")

    def test_review_action_errors_and_success(self):
        self.service.find_task.return_value = task_record()
        self.service.review_task.side_effect = InvalidReviewTransition("not ready")
        self.assertReplies(self.run_handler(telegram.reject_review, "task_1", "bad", "diff"),
                           "Review uygulanamadı")
        self.assertEqual(self.service.review_task.call_args.kwargs["reason"], "bad diff")
        self.service.review_task.side_effect = None
        self.service.review_task.return_value = SimpleNamespace(
            review_id="rev_1", status=SimpleNamespace(value="accepted"))
        self.assertReplies(self.run_handler(telegram.accept_review, "task_1"), "rev_1", "accepted")
        self.assertIsNone(self.service.review_task.call_args.kwargs["reason"])

    def test_task_action_transition_error_and_success(self):
        self.service.find_task.return_value = task_record()
        self.service.retry_task.side_effect = InvalidTaskTransition("running")
        self.assertReplies(self.run_handler(telegram.retry_task, "task_1"), "İşlem uygulanamadı")
        self.service.resume_task.return_value = task_record()
        self.assertReplies(self.run_handler(telegram.resume_task, "task_1"), "task_1: queued")

    def test_cleanup_status_error_and_summary(self):
        self.service.discover_cleanup_candidates.side_effect = ValueError("no project")
        self.assertReplies(self.run_handler(telegram.cleanup_status, "demo"),
                           "Cleanup durumu okunamadı: no project")
        self.service.discover_cleanup_candidates.side_effect = None
        self.service.discover_cleanup_candidates.return_value = [
            SimpleNamespace(eligible=True), SimpleNamespace(eligible=False)]
        self.service.list_cleanup_plans.return_value = ([], [])
        self.bot_data["current_project"] = "demo"
        self.assertReplies(self.run_handler(telegram.cleanup_status),
                           "eligible=1, preserved=1, latest plan=none")


class ReadOnlyViewTests(HandlerHarness):
    def test_status_without_task_uses_current_project(self):
        self.assertReplies(self.run_handler(telegram.status), "Aktif proje seçili değil")
        self.bot_data["current_project"] = "demo"
        self.service.read_context.return_value = "context body"
        self.assertReplies(self.run_handler(telegram.status), "CONTEXT.md (`demo`)", "context body")

    def test_status_hides_advisory_reviews_without_capability(self):
        self.service.find_task.return_value = task_record(advisory_reviews=[{"x": 1}])
        self.service.can.return_value = False
        with mock.patch.object(telegram, "_format_task", side_effect=lambda d: repr(sorted(d))) as fmt:
            self.run_handler(telegram.status, "task_1")
        self.assertNotIn("advisory_reviews", fmt.call_args.args[0])

    def test_tasks_empty_and_listed(self):
        self.service.list_tasks.return_value = []
        self.assertReplies(self.run_handler(telegram.tasks), "Henüz task yok")
        self.service.list_tasks.return_value = [task_record()]
        self.assertReplies(self.run_handler(telegram.tasks), "queued | demo | task_1")

    def test_observe_and_remote_views(self):
        self.service.find_task.return_value = task_record()
        self.service.get_task_observability.return_value = {
            "usage_summary": {"count": 2, "duration_ms": 5},
            "timeline": {"items": [{"kind": "run", "status": "ok", "title": "t"}]},
            "trace": {"trace_id": "tr_1"}, "blocker": {"code": "quota"},
        }
        self.assertReplies(self.run_handler(telegram.observe_task, "task_1"),
                           "tr_1", "Usage operations: 2", "Blocked: quota", "run | ok | t")
        self.service.get_remote_delivery_records.return_value = {
            "deliveries": [{"delivery_id": "d1", "status": "pushed", "remote_name": "origin",
                            "remote_branch": "b", "source_commit": "c" * 40,
                            "source_provenance": {"task_id": "task_1"}}],
            "pull_requests": [{"delivery_id": "d1", "remote_pr_number": 7, "status": "open",
                               "remote_state": "open"}],
        }
        self.assertReplies(self.run_handler(telegram.remote_status, "task_1"),
                           "pushed | origin/b", "PR 7 | open")

    def test_supervisor_pilot_and_issue_views(self):
        self.service.get_supervisor_health.return_value = {"state": "running", "pid": 9}
        self.assertReplies(self.run_handler(telegram.supervisor_status), "Supervisor: RUNNING", "PID: 9")
        self.service.get_system_health_report.return_value = {
            "status": "ok", "checks": [{"name": "disk", "status": "attention"}]}
        self.service.get_maintenance_state.return_value = None
        self.assertReplies(self.run_handler(telegram.pilot_health),
                           "Pilot health: OK", "Maintenance: OFF", "attention: disk")
        self.service.list_issues.return_value = []
        self.assertReplies(self.run_handler(telegram.issues), "issue yok")
        self.service.list_issues.return_value = [
            {"project": "demo", "record_type": "outbox", "path": "p", "error": "e"}]
        self.assertReplies(self.run_handler(telegram.issues), "demo | outbox | p | e")

    def test_review_and_publish_views(self):
        self.service.find_task.return_value = task_record(
            publish={"status": "merged", "preflight_result": {"conflicted_files": ["a.py"]}})
        with mock.patch.object(telegram, "_format_task", return_value="formatted"):
            self.assertReplies(self.run_handler(telegram.review_task, "task_1"), "formatted")
        self.assertReplies(self.run_handler(telegram.publish_status, "task_1"),
                           "Publish: merged", "Conflicts: a.py")

    def test_plan_status_not_found_denied_and_found(self):
        self.service.list_projects.return_value = ["demo"]
        self.service.get_plan_details.side_effect = FileNotFoundError("goal")
        self.assertReplies(self.run_handler(telegram.plan_status, "goal_1"), "Goal bulunamadı")
        self.assertReplies(self.run_handler(telegram.plan_publish_status, "goal_1"), "Goal bulunamadı")
        self.service.can.return_value = False
        self.assertReplies(self.run_handler(telegram.plan_status, "goal_1"), "yetkiniz yok")
        self.service.can.return_value = True
        self.service.get_plan_details.side_effect = None
        self.service.get_plan_details.return_value = {
            "goal": {"title": "G", "goal_id": "goal_1", "project": "demo", "status": "active"},
            "versions": [{"version": 2, "execution": {"status": "running"},
                          "nodes": [{"node_key": "n1", "depends_on": [], "task_id": "task_1"}]}],
            "integrations": [{"status": "ready", "integration_workspace": {"conflicts": ["x"]}}],
            "plan_publishes": [{"status": "proposed"}],
        }
        self.assertReplies(self.run_handler(telegram.plan_status, "goal_1"),
                           "Approved version: 2", "- n1: - (depends: root; task: task_1)")
        self.assertReplies(self.run_handler(telegram.plan_publish_status, "goal_1"),
                           "Integration: ready", "Conflicts: x", "Publish: proposed")


class ProjectAndSubmissionTests(HandlerHarness):
    def test_set_project_show_reset_and_select(self):
        self.assertReplies(self.run_handler(telegram.set_project), "Mevcut proje modu: otomatik")
        self.bot_data["current_project"] = "old"
        self.assertReplies(self.run_handler(telegram.set_project, "auto"), "otomatik olarak ayarlandı")
        self.assertIsNone(self.bot_data["current_project"])
        self.assertReplies(self.run_handler(telegram.set_project, "My", "Demo"), "Aktif proje:")
        self.service.ensure_project.assert_called_once_with(self.bot_data["current_project"])

    def test_submission_rejected_and_accepted(self):
        self.service.submit_task.side_effect = ValueError("empty")
        self.assertReplies(self.run_handler(telegram.handle_media_and_task, text="build it"),
                           "Görev reddedildi: empty")
        self.service.submit_task.side_effect = None
        self.service.submit_task.return_value = SimpleNamespace(
            project="demo", task_id="task_9", agent="codex")
        self.assertReplies(self.run_handler(telegram.handle_media_and_task, caption="cap"),
                           "task_9", "codex için queued")
        self.assertEqual(self.service.submit_task.call_args.args[0], "cap")

    # --- #45: plain messages keep the default (code.modify) routing ------
    def test_plain_message_submits_without_capabilities(self):
        self.service.submit_task.return_value = SimpleNamespace(
            project="demo", task_id="task_9", agent="codex")
        self.run_handler(telegram.handle_media_and_task, text="Salt okuma: README'yi incele")
        self.service.submit_task.assert_called_once()
        call = self.service.submit_task.call_args
        self.assertEqual(call.args, ("Salt okuma: README'yi incele",))
        self.assertNotIn("required_capabilities", call.kwargs)

    # --- #45: /analyze submits a read-only research.perform task ---------
    def test_analyze_submits_research_perform_task(self):
        self.bot_data["current_project"] = "demo"
        self.service.agent_registry.default_agent = "claude-code"
        self.service.submit_task.return_value = SimpleNamespace(
            project="demo", task_id="task_9", agent="codex")
        replies = self.run_handler(telegram.analyze_task, "README'yi", "incele")
        self.assertReplies(replies, "task_9", "codex için queued", "Salt okuma görevi alındı")
        self.service.submit_task.assert_called_once_with(
            "README'yi incele",
            principal=mock.sentinel.principal,
            agent="codex",
            project_name="demo",
            source="Telegram Remote Gateway",
            required_capabilities=("research.perform",),
        )

    def test_analyze_usage_text_is_exact(self):
        for args in ((), ("  ",)):
            with self.subTest(args=args):
                self.assertEqual(
                    self.run_handler(telegram.analyze_task, *args),
                    ["Kullanım: /analyze <görev metni>\n"
                     "Salt okuma görevi: dosya değiştirmez, yayınlanacak değişiklik üretmez."],
                )
        self.service.submit_task.assert_not_called()

    def test_analyze_denied_and_rejected(self):
        self.service.submit_task.side_effect = denied()
        self.assertReplies(self.run_handler(telegram.analyze_task, "incele"), "yetkiniz yok")
        self.service.submit_task.side_effect = ValueError("no_eligible_agent")
        self.assertReplies(self.run_handler(telegram.analyze_task, "incele"),
                           "Görev reddedildi: no_eligible_agent")

    def test_analyze_unauthorized_user_gets_no_reply(self):
        self.assertEqual(self.run_handler(telegram.analyze_task, "x", user=OPERATOR + 1), [])
        self.service.submit_task.assert_not_called()

    def test_start_help_lists_analyze(self):
        self.assertReplies(self.run_handler(telegram.start), "/analyze <görev metni>")

    def test_analyze_command_is_registered(self):
        settings = SimpleNamespace(telegram_token="123456:TEST", allowed_user_id=OPERATOR)
        application = telegram.build_application(settings=settings, service=self.service)
        handlers = {
            command: handler.callback
            for group in application.handlers.values()
            for handler in group
            for command in getattr(handler, "commands", ())
        }
        self.assertIs(handlers.get("analyze"), telegram.analyze_task)

    def test_submission_denied(self):
        self.service.submit_task.side_effect = denied()
        self.assertReplies(self.run_handler(telegram.handle_media_and_task), "yetkiniz yok")
        self.assertEqual(self.service.submit_task.call_args.args[0],
                         "Görsel/Dosya içeriğini incele ve gerekli kodu yaz.")

    def test_photo_and_document_are_downloaded(self):
        self.service.submit_task.return_value = SimpleNamespace(project="p", task_id="t", agent="a")
        file = SimpleNamespace(download_as_bytearray=mock.AsyncMock(return_value=bytearray(b"img")))
        photo = [SimpleNamespace(get_file=mock.AsyncMock()),
                 SimpleNamespace(get_file=mock.AsyncMock(return_value=file))]
        self.run_handler(telegram.handle_media_and_task, photo=photo)
        kwargs = self.service.submit_task.call_args.kwargs
        self.assertEqual((kwargs["asset_name"], kwargs["asset_content"]), ("photo.jpg", b"img"))
        document = SimpleNamespace(file_name="../../etc/notes.txt",
                                   get_file=mock.AsyncMock(return_value=file))
        self.run_handler(telegram.handle_media_and_task, document=document)
        self.assertEqual(self.service.submit_task.call_args.kwargs["asset_name"], "notes.txt")
        document.file_name = None
        self.run_handler(telegram.handle_media_and_task, document=document)
        self.assertEqual(self.service.submit_task.call_args.kwargs["asset_name"], "upload.bin")


if __name__ == "__main__":
    unittest.main()
