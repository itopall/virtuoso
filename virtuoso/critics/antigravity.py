"""Read-only Antigravity adapter for bounded plan criticism."""

import json
import math
import os
from pathlib import Path

from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.core.models import WorkspaceAccessPolicy
from virtuoso.core.plan_critic import (
    ALLOWED_CATEGORIES,
    ALLOWED_SEVERITIES,
    PlanCritic,
    PlanCriticError,
    parse_plan_critic_output,
)
from virtuoso.process import ProcessRunner


# Antigravity 1.1.12 authenticates through its HOME-owned provider state. The
# remaining entries are limited to executable/runtime lookup, locale, temporary
# files, and system TLS trust. Provider/API key variables and service-specific
# variables are intentionally not inherited.
ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST = frozenset({
    "HOME", "PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    "TMPDIR", "TMP", "TEMP", "SSL_CERT_FILE", "SSL_CERT_DIR",
})

_ENVELOPE_FIELDS = frozenset({
    "conversation_id", "status", "response", "duration_seconds", "num_turns",
    "structured_output", "json_schema", "usage",
})
_USAGE_FIELDS = frozenset({
    "input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens",
    "total_tokens",
})


class AntigravityPlanCritic(PlanCritic):
    def __init__(self, definition, process_runner=None):
        self.definition = definition
        self.process_runner = process_runner or ProcessRunner()

    def review(self, context):
        project = Path(context.project_path).resolve()
        if not project.is_dir():
            raise PlanCriticError("critic_project_cwd_invalid")
        adapter = AntigravityAdapter(
            self.definition.name, "Antigravity Plan Critic",
            self.definition.executable, self.definition.timeout_seconds,
            process_runner=self.process_runner,
        )
        environment = self.sanitized_environment()
        capability = adapter.detect_read_only(
            environment=environment, inherit_environment=False,
        )
        if (
            not capability.available
            or not capability.supported
            or not capability.executable
            or capability.version != self.definition.version
        ):
            raise PlanCriticError(capability.reason or "critic_provider_unsupported")
        access = WorkspaceAccessPolicy.for_workspace(project, mutation_required=False)
        prompt = self.build_prompt(context)
        schema = self.build_output_schema(context)
        argv = self.build_structured_command(
            capability.executable, prompt, schema, project, access,
        )
        if (
            argv[1:3] != ["--output-format", "json"]
            or argv[3] != "--json-schema"
            or argv[5:9] != ["--sandbox", "--mode", "plan", "--print"]
            or argv[argv.index("--print") + 1] != prompt
            or argv[-1] != prompt
            or "accept-edits" in argv
            or "--add-dir" in argv
            or "--dangerously-skip-permissions" in argv
            or access.write_roots
            or access.mutation_required
            or access.read_root != str(project)
        ):
            raise PlanCriticError("critic_read_only_argv_contract_invalid")
        result = self.process_runner.run(
            argv, actor=f"plan-critic:{self.definition.name}", cwd=project,
            timeout_seconds=self.definition.timeout_seconds,
            max_stdout_bytes=self.definition.max_output_bytes,
            max_stderr_bytes=16 * 1024,
            environment=environment,
            inherit_environment=False,
            strict_output_encoding=True,
        )
        if not result.success:
            raise PlanCriticError(result.error_type or "critic_process_failure")
        structured_output = self.parse_provider_envelope(
            result.stdout, schema, max_output_bytes=self.definition.max_output_bytes,
        )
        return parse_plan_critic_output(
            json.dumps(
                structured_output, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False,
            ),
            context,
            provider_identity=self.definition.name,
            provider_version=self.definition.version,
            max_findings=self.definition.max_findings,
            max_summary_chars=self.definition.max_summary_chars,
            max_finding_chars=self.definition.max_finding_chars,
            max_output_bytes=self.definition.max_output_bytes,
        )

    @staticmethod
    def sanitized_environment(source=None):
        values = os.environ if source is None else source
        return {
            key: values[key]
            for key in ANTIGRAVITY_CRITIC_ENVIRONMENT_ALLOWLIST
            if key in values
        }

    def build_output_schema(self, context):
        text_limit = self.definition.max_finding_chars
        task_reference = {
            "type": "string", "enum": list(context.known_task_keys),
        }
        epic_reference = {
            "type": "string", "enum": list(context.known_epic_keys),
        }
        edge_shape = {
            "type": "object",
            "additionalProperties": False,
            "required": ["prerequisite_task_key", "dependent_task_key"],
            "properties": {
                "prerequisite_task_key": task_reference,
                "dependent_task_key": task_reference,
            },
        }
        if context.known_dependency_edges:
            edge_shape = {
                "oneOf": [
                    {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "prerequisite_task_key", "dependent_task_key",
                        ],
                        "properties": {
                            "prerequisite_task_key": {
                                "type": "string", "const": prerequisite,
                            },
                            "dependent_task_key": {
                                "type": "string", "const": dependent,
                            },
                        },
                    }
                    for prerequisite, dependent in context.known_dependency_edges
                ],
            }
        finding = {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "severity", "category", "title", "description",
                "affected_epic_keys", "affected_task_keys", "recommendation",
            ],
            "properties": {
                "severity": {
                    "type": "string", "enum": sorted(ALLOWED_SEVERITIES),
                },
                "category": {
                    "type": "string", "enum": sorted(ALLOWED_CATEGORIES),
                },
                "title": {
                    "type": "string", "minLength": 1,
                    "maxLength": min(300, text_limit),
                },
                "description": {
                    "type": "string", "minLength": 1,
                    "maxLength": text_limit,
                },
                "affected_epic_keys": {
                    "type": "array", "maxItems": 100, "uniqueItems": True,
                    "items": epic_reference,
                },
                "affected_task_keys": {
                    "type": "array", "maxItems": 100, "uniqueItems": True,
                    "items": task_reference,
                },
                "affected_dependency_edges": {
                    "type": "array",
                    "maxItems": min(100, len(context.known_dependency_edges)),
                    "uniqueItems": True,
                    "items": edge_shape,
                },
                "recommendation": {
                    "type": "string", "minLength": 1,
                    "maxLength": text_limit,
                },
            },
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "schema_version", "summary", "overall_risk", "findings",
            ],
            "properties": {
                "schema_version": {"type": "integer", "const": 1},
                "summary": {
                    "type": "string", "minLength": 1,
                    "maxLength": self.definition.max_summary_chars,
                },
                "overall_risk": {
                    "type": "string", "enum": sorted(ALLOWED_SEVERITIES),
                },
                "findings": {
                    "type": "array", "maxItems": self.definition.max_findings,
                    "items": finding,
                },
            },
        }

    @staticmethod
    def build_structured_command(executable, prompt, schema, project, access):
        workspace = Path(project).resolve()
        if (
            access.read_root != str(workspace)
            or access.write_roots
            or access.mutation_required
        ):
            raise PlanCriticError("critic_read_only_workspace_contract_invalid")
        schema_argument = json.dumps(
            schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        return [
            executable,
            "--output-format", "json",
            "--json-schema", schema_argument,
            "--sandbox",
            "--mode", "plan",
            "--print", prompt,
        ]

    @staticmethod
    def parse_provider_envelope(output, expected_schema, *, max_output_bytes):
        if isinstance(output, bytes):
            try:
                output = output.decode("utf-8", errors="strict")
            except UnicodeDecodeError as error:
                raise PlanCriticError("critic_output_encoding_invalid") from error
        if not isinstance(output, str):
            raise PlanCriticError("critic_provider_output_must_be_text")
        try:
            size = len(output.encode("utf-8", errors="strict"))
        except UnicodeEncodeError as error:
            raise PlanCriticError("critic_output_encoding_invalid") from error
        if size > max_output_bytes:
            raise PlanCriticError("critic_output_size_exceeded")
        try:
            envelope = json.loads(
                output,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_json_constant,
            )
        except PlanCriticError:
            raise
        except (json.JSONDecodeError, UnicodeError) as error:
            raise PlanCriticError("critic_provider_envelope_json_invalid") from error
        if not isinstance(envelope, dict) or not isinstance(
            envelope.get("status"), str
        ):
            raise PlanCriticError("critic_provider_envelope_schema_invalid")
        if envelope["status"] in {"ERROR", "CANCELED"}:
            raise PlanCriticError(f"critic_provider_status_{envelope['status'].lower()}")
        if envelope["status"] != "SUCCESS":
            raise PlanCriticError("critic_provider_envelope_schema_invalid")
        if set(envelope) != _ENVELOPE_FIELDS:
            raise PlanCriticError("critic_provider_envelope_schema_invalid")
        if (
            not isinstance(envelope["conversation_id"], str)
            or not envelope["conversation_id"]
            or len(envelope["conversation_id"]) > 128
            or not isinstance(envelope["response"], str)
            or isinstance(envelope["duration_seconds"], bool)
            or not isinstance(envelope["duration_seconds"], (int, float))
            or envelope["duration_seconds"] < 0
            or not math.isfinite(envelope["duration_seconds"])
            or isinstance(envelope["num_turns"], bool)
            or not isinstance(envelope["num_turns"], int)
            or envelope["num_turns"] < 1
            or not isinstance(envelope["structured_output"], dict)
            or envelope["json_schema"] != expected_schema
            or not isinstance(envelope["usage"], dict)
            or set(envelope["usage"]) != _USAGE_FIELDS
            or any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in envelope["usage"].values()
            )
        ):
            raise PlanCriticError("critic_provider_envelope_schema_invalid")
        return envelope["structured_output"]

    @staticmethod
    def build_prompt(context):
        return (
            "You are reviewing a software implementation plan.\n\n"
            "You are NOT allowed to modify the plan.\n"
            "You are NOT allowed to authorize execution.\n\n"
            "Evaluate missing architectural components, incorrect task dependencies, "
            "tasks that are too large or too small/noisy, hidden logical cycles, "
            "unnecessary serialization, unsafe assumed parallelism, validation gaps, "
            "omitted cross-cutting concerns, likely merge/conflict risks, and security "
            "or reliability concerns relevant to the objective.\n\n"
            "Return JSON only using schema_version, summary, overall_risk, and findings. "
            "Each finding must contain severity, category, title, description, "
            "affected_epic_keys, affected_task_keys, optional affected_dependency_edges, "
            "and recommendation. Do not rewrite the plan. Do not output code patches. "
            "Do not output shell commands. Do not select agents. Do not approve or reject. "
            "Do not recommend autonomous publication. Virtuoso structural validation "
            "remains authoritative.\n\nBOUND INPUT:\n" + context.serialized_input
        )


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise PlanCriticError("critic_provider_envelope_duplicate_key")
        value[key] = item
    return value


def _reject_json_constant(value):
    raise PlanCriticError(f"critic_provider_envelope_constant_invalid:{value}")
