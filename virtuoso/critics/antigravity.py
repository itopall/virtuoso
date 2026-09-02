"""Read-only Antigravity adapter for bounded plan criticism."""

from pathlib import Path

from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.core.models import WorkspaceAccessPolicy
from virtuoso.core.plan_critic import (
    PlanCritic,
    PlanCriticError,
    parse_plan_critic_output,
)
from virtuoso.process import ProcessRunner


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
        capability = adapter.detect_read_only()
        if (
            not capability.available
            or not capability.supported
            or not capability.executable
            or capability.version != self.definition.version
        ):
            raise PlanCriticError(capability.reason or "critic_provider_unsupported")
        access = WorkspaceAccessPolicy.for_workspace(project, mutation_required=False)
        prompt = self.build_prompt(context)
        argv = adapter.build_command(capability.executable, prompt, project, access)
        if (
            argv[1:7] != [
                "--output-format", "text", "--print", "--sandbox", "--mode", "plan",
            ]
            or "accept-edits" in argv
            or "--add-dir" in argv
            or access.write_roots
            or access.read_root != str(project)
        ):
            raise PlanCriticError("critic_read_only_argv_contract_invalid")
        result = self.process_runner.run(
            argv, actor=f"plan-critic:{self.definition.name}", cwd=project,
            timeout_seconds=self.definition.timeout_seconds,
            max_stdout_bytes=self.definition.max_output_bytes,
            max_stderr_bytes=16 * 1024,
        )
        if not result.success:
            raise PlanCriticError(result.error_type or "critic_process_failure")
        return parse_plan_critic_output(
            result.stdout, context,
            provider_identity=self.definition.name,
            provider_version=self.definition.version,
            max_findings=self.definition.max_findings,
            max_summary_chars=self.definition.max_summary_chars,
            max_finding_chars=self.definition.max_finding_chars,
            max_output_bytes=self.definition.max_output_bytes,
        )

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
