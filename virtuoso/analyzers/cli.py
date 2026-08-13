"""Configured CLI analyzer using the shared argv-only process boundary."""

import json
import shutil

from virtuoso.core.analyzer import (
    AnalyzerContext,
    AnalyzerExecutionError,
    RequirementSuggestion,
    TaskRequirementAnalyzer,
    parse_structured_suggestion,
)
from virtuoso.process import ProcessRunner
from virtuoso.core.redaction import ConservativeContextRedactor, ContextRedactor


class ConfiguredCliRequirementAnalyzer(TaskRequirementAnalyzer):
    def __init__(self, definition, process_runner=None, redactor: ContextRedactor = None) -> None:
        self.definition = definition
        self.name = definition.name
        self.version = definition.version
        self.process_runner = process_runner or ProcessRunner()
        self.redactor = redactor or ConservativeContextRedactor()

    def analyze(self, context: AnalyzerContext) -> RequirementSuggestion:
        executable = shutil.which(self.definition.executable)
        if not executable:
            raise AnalyzerExecutionError("analyzer_unavailable")
        prompt = self._prompt(context)
        argv = [
            executable,
            *(prompt if item == "{prompt}" else item for item in self.definition.arguments),
        ]
        result = self.process_runner.run(
            argv,
            actor=f"analyzer:{self.name}",
            timeout_seconds=self.definition.timeout_seconds,
            max_stdout_bytes=16 * 1024,
            max_stderr_bytes=8 * 1024,
        )
        if not result.success:
            raise AnalyzerExecutionError(result.error_type or "analyzer_nonzero_exit")
        return parse_structured_suggestion(
            result.stdout,
            context,
            analyzer=self.name,
            analyzer_version=self.version,
        )

    def _prompt(self, context: AnalyzerContext) -> str:
        contract = {
            "schema_version": 1,
            "required_capabilities": ["one or more known capability names"],
            "preferred_capabilities": [],
            "task_kind": "one closed task kind",
            "confidence": 0.0,
            "reason": "concise justification; no hidden reasoning",
        }
        policy = {
            key: context.project_policy.get(key, [])
            for key in (
                "required_capabilities",
                "preferred_capabilities",
                "preferred_agents",
                "excluded_agents",
            )
        }
        return (
            "Advisory analysis only. Return exactly one JSON object and no prose. "
            "Use only the known capabilities and do not execute code.\n"
            f"Project: {context.project}\n"
            f"Known capabilities: {json.dumps([item.value for item in context.known_capabilities])}\n"
            f"Project routing policy summary: {json.dumps(policy, sort_keys=True)}\n"
            f"Output contract: {json.dumps(contract, sort_keys=True)}\n"
            f"Task text:\n{self.redactor.redact_text(context.task_text, max_chars=32000)}"
        )
