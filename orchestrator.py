#!/usr/bin/env python3
"""Backward-compatible CLI wrapper for the Virtuoso package."""

import argparse
import platform
from pathlib import Path

from virtuoso.agents.antigravity import AntigravityAdapter
from virtuoso.agents.base import BaseAgentAdapter
from virtuoso.agents.claude import ClaudeAdapter, ClaudeCodeAdapter
from virtuoso.agents.codex import CodexAdapter
from virtuoso.agents.registry import AgentRegistry, default_agent_config_path
from virtuoso.agents.capabilities import DEFAULT_TASK_CAPABILITIES, parse_agent_capabilities
from virtuoso.core.orchestrator import Orchestrator
from virtuoso.core.routing import AgentRouter, RoutingRequest
from virtuoso.core.requirements import (
    CompositeTaskRequirementResolver,
    TaskRequirementContext,
)
from virtuoso.storage.routing_policy import ProjectRoutingPolicyLoader
from virtuoso.storage.project_store import ProjectStore
from virtuoso.vcs.git import GitAdapter


SYSTEM_OS = platform.system()


class QuotaExceededException(Exception):
    """Deprecated compatibility exception; normalized results now carry quota."""


class MemoryManager(ProjectStore):
    """Backward-compatible name for the package-level ProjectStore."""

    def __init__(self, project_path: str = "."):
        super().__init__(Path(project_path))


class AgentOrchestrator:
    """Compatibility facade preserving the original ``run_task`` interface."""

    def __init__(self, project_path: str = ".", config_path: str = None):
        self.memory = MemoryManager(project_path)
        self.agent_registry = AgentRegistry.from_file(
            Path(config_path) if config_path else default_agent_config_path()
        )
        self.core = Orchestrator(self.agent_registry)

    @property
    def registry(self):
        return {key: self.agent_registry.get(key) for key in self.agent_registry.keys()}

    def run_task(
        self,
        agent_key: str,
        task_file: str,
        *,
        required_capabilities=(),
        preferred_capabilities=(),
    ) -> bool:
        required = parse_agent_capabilities(
            required_capabilities or DEFAULT_TASK_CAPABILITIES,
            field_name="required_capabilities",
        )
        preferred = parse_agent_capabilities(
            preferred_capabilities,
            field_name="preferred_capabilities",
            allow_empty=True,
        )
        resolution = CompositeTaskRequirementResolver(
            ProjectRoutingPolicyLoader(self.memory, self.agent_registry)
        ).resolve(
            TaskRequirementContext(
                task_id=Path(task_file).stem,
                project=self.memory.project_name,
                outer_attempt=1,
                required_capabilities=required,
                preferred_capabilities=preferred,
            )
        )
        decision = AgentRouter(self.agent_registry).route(
            RoutingRequest.from_requirements(agent_key, resolution),
            attempt=1,
        )
        if decision.selected_agent is None:
            self.memory.log_action("router", decision.reason, "BLOCKED")
            return False
        outcome = self.core.execute_path(
            self.memory, Path(task_file), decision.selected_agent
        )
        if outcome.success and outcome.completed_by:
            self.memory.log_action(
                outcome.completed_by, f"Processed {task_file}", "SUCCESS"
            )
            self.memory.update_handoff(
                outcome.completed_by, f"`{task_file}` görevi tamamlandı."
            )
            self.commit_to_git(outcome.completed_by, task_file)
            return True

        self.memory.log_action(
            outcome.result.agent,
            f"Failed {task_file}: {outcome.result.error_type}",
            "FAILED",
        )
        return False

    def commit_to_git(self, agent_name: str, task_file: str) -> None:
        """Commit only coordination paths without consuming unrelated staging."""
        try:
            message = (
                f"ai({agent_name})[{SYSTEM_OS}]: {Path(task_file).name} işlendi"
            )
            result = GitAdapter.discover(self.memory.project_path).commit(
                message, self.memory.coordination_snapshot_paths()
            )
            if not result.success:
                raise RuntimeError(result.stderr or result.error_type)
            if result.changed:
                print(f"✔ [.ai/] Git katmanına commit edildi ({SYSTEM_OS}).")
        except Exception as error:
            print(f"Git commit uyarısı: {error}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-Platform AI Router & Orchestrator"
    )
    parser.add_argument(
        "--init-project",
        nargs="?",
        const="new-project",
        help="Yeni proje için .ai/ yapısını sıfırdan kurar",
    )
    parser.add_argument("--agent", help="Tetiklenecek ajan adı")
    parser.add_argument(
        "--require-capability",
        action="append",
        default=[],
        help="Required declarative agent capability (repeatable)",
    )
    parser.add_argument(
        "--prefer-capability",
        action="append",
        default=[],
        help="Preferred declarative agent capability (repeatable)",
    )
    parser.add_argument("--task", help="Çalıştırılacak task dosyasının yolu")
    parser.add_argument("--project", default=".", help="Projenin kök dizini")
    parser.add_argument("--agent-config", help="Agent registry JSON yolu")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    orchestrator = AgentOrchestrator(args.project, config_path=args.agent_config)
    if args.init_project:
        print("✅ Proje için .ai/ altyapısı başarıyla kuruldu!")
        return 0
    if args.agent and args.task:
        return 0 if orchestrator.run_task(
            args.agent,
            args.task,
            required_capabilities=args.require_capability,
            preferred_capabilities=args.prefer_capability,
        ) else 1
    print(
        "⚠️ Lütfen geçerli bir komut girin. Örn: python3 orchestrator.py "
        "--init-project veya --agent claude-code --task .ai/tasks/task_001.md"
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
