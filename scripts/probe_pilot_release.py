#!/usr/bin/env python3
"""Standalone read-only compatibility probe executed with a target release Python."""

import argparse
import ast
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace


def _project(root: Path, name: str):
    path = root / name
    state = root / ".virtuoso" / "projects" / name
    ai = state if state.is_dir() else path / ".ai"
    return SimpleNamespace(
        project_name=name, project_path=path, state_dir=ai, ai_dir=ai,
        tasks_dir=ai / "tasks", assets_dir=ai / "assets",
        context_path=ai / "CONTEXT.md", conventions_path=ai / "conventions.md",
        handoff_path=ai / "handoff.md", log_path=ai / "audit.jsonl",
        migration_required=ai != state,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", required=True, type=Path)
    parser.add_argument("--projects-root", required=True, type=Path)
    parser.add_argument("--deployment-id", required=True)
    parser.add_argument("--architecture-version", required=True, type=int)
    args = parser.parse_args(argv)
    repository = args.repository_root.resolve()
    projects = args.projects_root.resolve()
    sys.path.insert(0, str(repository))
    os.environ["VIRTUOSO_REPOSITORY_ROOT"] = str(repository)
    os.environ["VIRTUOSO_PROJECTS_ROOT"] = str(projects)
    try:
        from virtuoso.storage.artifact_store import ArtifactStore
        from virtuoso.storage.plan_store import PlanStore
        from virtuoso.storage.pilot_store import PilotStateStore
        from virtuoso.storage.project_policy_store import ProjectPolicyStore
        from virtuoso.storage.task_store import TaskStore
        from virtuoso.storage.workspace_store import WorkspaceStore

        deployment = PilotStateStore(projects).deployment()
        if deployment is None or deployment.deployment_id != args.deployment_id:
            raise ValueError("deployment_identity_mismatch")
        if deployment.architecture_version != args.architecture_version:
            raise ValueError("architecture_schema_incompatible")
        failures, task_count, policy_count, migration_required = [], 0, 0, False
        for child in sorted(projects.iterdir()):
            if not child.is_dir() or child.name.startswith(".") or not (child / ".git").exists():
                continue
            project = _project(projects, child.name)
            migration_required = migration_required or project.migration_required
            tasks, issues = TaskStore(project).scan_tasks()
            failures.extend(str(item.error) for item in issues)
            failures.extend(str(item.error) for item in WorkspaceStore(project).scan()[1])
            failures.extend(str(item) for item in PlanStore(project).scan_issues())
            policies, issues = ProjectPolicyStore(project).policies()
            failures.extend(str(item) for item in issues)
            ProjectPolicyStore(project).current_activation()
            for task in tasks:
                failures.extend(str(item.error) for item in ArtifactStore(project).contexts(task.state.id)[1])
            task_count += len(tasks)
            policy_count += len(policies)
        launcher = repository / "scripts" / "run_pilot_service.py"
        tree = ast.parse(launcher.read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "Popen"]
        if not calls or any(
            not any(item.arg == "cwd" for item in node.keywords)
            or not any(item.arg == "shell" and isinstance(item.value, ast.Constant) and item.value.value is False for item in node.keywords)
            for node in calls
        ):
            raise ValueError("launcher_subprocess_contract_invalid")
        if failures:
            raise ValueError("record_readability_failed:" + failures[0][:300])
        print(json.dumps({
            "schema_version": 1, "status": "PASS",
            "architecture_version": args.architecture_version,
            "tasks_read": task_count, "policies_read": policy_count,
            "migration_required": migration_required,
        }, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(json.dumps({"schema_version": 1, "status": "FAIL", "reason": str(error)[:500]}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
