"""Generic argv-only advisory reviewer adapter."""

import json
import shutil

from virtuoso.core.advisory_review import (
    AdvisoryReviewContext,
    AdvisoryReviewExecutionError,
    AdvisoryReviewer,
    ReviewSuggestion,
    parse_review_suggestion,
)
from virtuoso.core.redaction import ConservativeContextRedactor, ContextRedactor
from virtuoso.process import ProcessRunner


class ConfiguredCliAdvisoryReviewer(AdvisoryReviewer):
    def __init__(self, definition, process_runner=None, redactor: ContextRedactor = None) -> None:
        self.definition = definition
        self.name = definition.name
        self.version = definition.version
        self.process_runner = process_runner or ProcessRunner()
        self.redactor = redactor or ConservativeContextRedactor()

    def review(self, context: AdvisoryReviewContext) -> ReviewSuggestion:
        executable = shutil.which(self.definition.executable)
        if not executable:
            raise AdvisoryReviewExecutionError("reviewer_unavailable")
        prompt = self.build_prompt(context)
        result = self.process_runner.run(
            [
                executable,
                *(prompt if item == "{prompt}" else item for item in self.definition.arguments),
            ],
            actor=f"reviewer:{self.name}",
            timeout_seconds=self.definition.timeout_seconds,
            max_stdout_bytes=min(
                2 * 1024 * 1024,
                self.definition.max_summary_chars
                + self.definition.max_findings
                * (2 * self.definition.max_finding_chars + 600)
                + 4096,
            ),
            max_stderr_bytes=16 * 1024,
        )
        if not result.success:
            raise AdvisoryReviewExecutionError(result.error_type or "reviewer_nonzero_exit")
        return parse_review_suggestion(
            result.stdout,
            context,
            reviewer=self.name,
            reviewer_version=self.version,
            max_findings=self.definition.max_findings,
            max_summary_chars=self.definition.max_summary_chars,
            max_finding_chars=self.definition.max_finding_chars,
        )

    def build_prompt(self, context: AdvisoryReviewContext) -> str:
        task = self.redactor.redact_text(context.task_description, max_chars=32000)
        patch = self.redactor.redact_text(
            context.patch, max_chars=self.definition.max_patch_bytes
        )
        conventions = self.redactor.redact_text(context.conventions, max_chars=16000)
        validation = self.redactor.redact_mapping(context.validation, max_chars=16000)
        contract = {
            "schema_version": 1,
            "verdict": "looks_good|needs_changes|high_risk|uncertain",
            "confidence": 0.0,
            "summary": "concise evidence-based summary",
            "findings": [
                {
                    "finding_id": "finding_unique",
                    "severity": "info|low|medium|high|critical",
                    "category": "correctness|security|reliability|testing|maintainability|performance|documentation|architecture|other",
                    "file": None,
                    "line_start": None,
                    "line_end": None,
                    "title": "bounded title",
                    "message": "bounded evidence",
                    "suggested_action": "bounded action",
                }
            ],
        }
        return (
            "Advisory review only. Do not accept, reject, publish, execute, or edit. "
            "Return exactly one JSON object and no hidden reasoning.\n"
            f"Project: {context.project}\nSnapshot: {context.snapshot_commit}\n"
            f"Base: {context.base_revision}\nChanged files: {json.dumps(context.changed_files)}\n"
            f"Validation: {json.dumps(validation, sort_keys=True)}\n"
            f"Conventions:\n{conventions}\nTask:\n{task}\n"
            f"Output contract: {json.dumps(contract, sort_keys=True)}\n"
            f"Snapshot patch:\n{patch}"
        )
