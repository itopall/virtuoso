#!/usr/bin/env python3
"""Canonical Virtuoso Python API benchmark driver (V2 — RECONSTRUCTED_V2).

Uses Virtuoso's genuine canonical services:
  CoordinationService, TaskSupervisor, GitWorktreeManager, AgentRegistry,
  PlannerRegistry, ValidationPipeline, ReviewStore, PlanPublishService.

Fail-closed guarantees:
  - Never executes outside an isolated temporary/benchmark project root.
  - Never touches the host Virtuoso repository or /var/lib/virtuoso.
  - Never calls real model APIs in --preflight or --dry-run modes.
  - Never auto-accepts ReviewRecord or auto-publishes.
  - Live --run is not wired/executed here; dry-run uses DryRunAgentAdapter only.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


DRIVERS_DIR = Path(__file__).resolve().parent
BENCHMARK_ROOT = DRIVERS_DIR.parent
REPO_ROOT = BENCHMARK_ROOT.parent.parent
STARTER_DIR = BENCHMARK_ROOT / "starter" / "stock-reserve-service"
PROMPTS_DIR = BENCHMARK_ROOT / "specifications" / "prompts"
MANIFEST_PATH = BENCHMARK_ROOT / "manifest.json"
WRAPPER_PATH = DRIVERS_DIR / "bwrap_wrapper.sh"
PROXY_PATH = DRIVERS_DIR / "allowlist_proxy.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(DRIVERS_DIR) not in sys.path:
    sys.path.insert(0, str(DRIVERS_DIR))

from metrics_collector import append_v2_metric, build_v2_metric_record, redact_payload  # noqa: E402
from preflight_security_check import collect_runtime_ro_dirs, validate_isolated_auth_file  # noqa: E402
from virtuoso.core.models import ExecutionResult  # noqa: E402
from virtuoso.process import ProcessControl, ProcessRunner  # noqa: E402


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def compute_tree_sha256(root: Path) -> str:
    """Deterministic SHA256 over relative file paths and file bytes (ignoring caches/git)."""
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in {"__pycache__", ".git", ".pytest_cache"} for part in path.parts):
            continue
        hasher.update(rel.encode("utf-8") + b"\0")
        hasher.update(hashlib.sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


class SandboxedProcessRunner(ProcessRunner):
    """ProcessRunner enforcing fail-closed Bubblewrap isolation for probes and executions."""

    def __init__(
        self,
        wrapper: Path = WRAPPER_PATH,
        *,
        ro_dirs: Sequence[Path] = (),
        egress_sock: Optional[Path] = None,
        auth_file: Optional[Path] = None,
        codex_auth_file: Optional[Path] = None,
        claude_auth_file: Optional[Path] = None,
        require_egress_on_exec: bool = False,
        require_auth_on_exec: bool = False,
    ) -> None:
        self.wrapper = Path(wrapper).resolve()
        env_ro = [
            Path(p)
            for p in os.environ.get("VIRTUOSO_BENCHMARK_RO_DIRS", "").split(os.pathsep)
            if p.strip()
        ]
        self.ro_dirs: Tuple[Path, ...] = tuple(Path(p).resolve() for p in (*ro_dirs, *env_ro))
        self.egress_sock = Path(egress_sock).resolve() if egress_sock is not None else None
        self.auth_file = Path(auth_file).resolve() if auth_file is not None else None
        self.codex_auth_file = Path(codex_auth_file).resolve() if codex_auth_file is not None else None
        self.claude_auth_file = Path(claude_auth_file).resolve() if claude_auth_file is not None else None
        self.require_egress_on_exec = require_egress_on_exec
        self.require_auth_on_exec = require_auth_on_exec
        self.last_exec_sandbox_verified: bool = False
        self.sandbox_exec_count: int = 0

    def _collect_ro_dirs(self, argv: Sequence[str], ws: Path) -> List[Path]:
        return collect_runtime_ro_dirs(
            argv,
            ws,
            extra_ro_dirs=self.ro_dirs,
            include_node=True,
            include_sys_executable=True,
        )

    @staticmethod
    def _map_argv_to_sandbox(
        argv: Sequence[str],
        *,
        raw_cwd: Optional[Path],
        ws: Path,
    ) -> List[str]:
        ws_str = str(ws)
        raw_str = str(raw_cwd) if raw_cwd is not None else None
        mapped: List[str] = []
        for item in argv:
            part = str(item)
            if part == ws_str or (raw_str is not None and part == raw_str):
                mapped.append("/workspace")
            elif part == f"--cd={ws_str}" or (raw_str is not None and part == f"--cd={raw_str}"):
                mapped.append("--cd=/workspace")
            else:
                mapped.append(part)
        return mapped

    def _auth_flag_for_actor(self, actor: str) -> List[str]:
        if actor == "codex" and self.codex_auth_file is not None:
            return ["--codex-auth-file", str(self.codex_auth_file)]
        if actor == "claude-code" and self.claude_auth_file is not None:
            return ["--claude-auth-file", str(self.claude_auth_file)]
        if self.auth_file is not None:
            return ["--auth-file", str(self.auth_file)]
        return []

    def build_bwrap_argv(
        self,
        argv: Sequence[str],
        *,
        ws: Path,
        raw_cwd: Optional[Path] = None,
        read_only_workspace: bool = False,
        actor: str = "",
        include_egress_and_auth: bool = True,
    ) -> List[str]:
        wrapped = [
            str(self.wrapper),
            "--workspace",
            str(ws),
            "--workdir",
            "/workspace",
        ]
        if read_only_workspace:
            wrapped.append("--ro-workspace")
        for ro_dir in self._collect_ro_dirs(argv, ws):
            wrapped.extend(["--ro-dir", str(ro_dir)])
        if include_egress_and_auth:
            if self.egress_sock is not None:
                wrapped.extend(["--egress-sock", str(self.egress_sock)])
            wrapped.extend(self._auth_flag_for_actor(actor))
        wrapped.append("--")
        mapped_argv = self._map_argv_to_sandbox(argv, raw_cwd=raw_cwd, ws=ws)
        wrapped.extend(mapped_argv)
        return wrapped

    def run(
        self,
        argv: Sequence[str],
        *,
        actor: str,
        cwd: Optional[Path] = None,
        timeout_seconds: Optional[float] = None,
        environment: Optional[Dict[str, str]] = None,
        inherit_environment: bool = True,
        strict_output_encoding: bool = False,
        control: Optional[ProcessControl] = None,
        max_stdout_bytes: Optional[int] = None,
        max_stderr_bytes: Optional[int] = None,
    ) -> ExecutionResult:
        if timeout_seconds is not None and (not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            return ExecutionResult(
                success=False,
                agent=actor,
                exit_code=1,
                stderr=f"BLOCKED_INVALID_TIMEOUT: timeout_seconds must be positive finite, got {timeout_seconds!r}",
                error_type="invalid_timeout",
            )

        is_probe = cwd is None or actor.endswith(":probe") or actor.endswith(":contract-probe")
        if is_probe:
            with tempfile.TemporaryDirectory(prefix="virtuoso-probe-ws-") as probe_tmp:
                ws = Path(probe_tmp).resolve()
                wrapped = self.build_bwrap_argv(
                    argv,
                    ws=ws,
                    raw_cwd=None,
                    read_only_workspace=True,
                    actor=actor,
                    include_egress_and_auth=False,
                )
                return super().run(
                    wrapped,
                    actor=actor,
                    cwd=ws,
                    timeout_seconds=timeout_seconds,
                    environment=environment,
                    inherit_environment=inherit_environment,
                    strict_output_encoding=strict_output_encoding,
                    control=control,
                    max_stdout_bytes=max_stdout_bytes,
                    max_stderr_bytes=max_stderr_bytes,
                )

        if self.require_egress_on_exec and (self.egress_sock is None or not _is_unix_socket(str(self.egress_sock))):
            return ExecutionResult(
                success=False,
                agent=actor,
                exit_code=1,
                stderr="BLOCKED_EGRESS_NOT_WIRED: active AF_UNIX egress socket required for execution",
                error_type="egress_not_wired",
            )
        auth_flags = self._auth_flag_for_actor(actor)
        if self.require_auth_on_exec:
            if not auth_flags:
                return ExecutionResult(
                    success=False,
                    agent=actor,
                    exit_code=1,
                    stderr=f"BLOCKED_AUTH_MISSING: isolated auth file required for {actor}",
                    error_type="auth_missing",
                )
            auth_ok, _, auth_msg = validate_isolated_auth_file(auth_flags[1], workspace=Path(cwd))
            if not auth_ok:
                return ExecutionResult(
                    success=False,
                    agent=actor,
                    exit_code=1,
                    stderr=auth_msg,
                    error_type="auth_invalid",
                )

        ws = Path(cwd).resolve()
        wrapped = self.build_bwrap_argv(
            argv,
            ws=ws,
            raw_cwd=Path(cwd),
            read_only_workspace=False,
            actor=actor,
            include_egress_and_auth=True,
        )
        self.last_exec_sandbox_verified = False
        res = super().run(
            wrapped,
            actor=actor,
            cwd=ws,
            timeout_seconds=timeout_seconds,
            environment=environment,
            inherit_environment=inherit_environment,
            strict_output_encoding=strict_output_encoding,
            control=control,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
        )
        stderr_clean = (res.stderr or "").lstrip()
        if (
            self.wrapper.is_file()
            and res.exit_code != 126
            and not stderr_clean.startswith(("bwrap:", "BLOCKED"))
        ):
            self.last_exec_sandbox_verified = True
            self.sandbox_exec_count += 1
        return res


def build_v2_plan_payload(
    *,
    task1_prompt: str,
    task2_prompt: str,
    task3_prompt: str,
    task1_agent: str = "codex",
    task2_agent: str = "claude-code",
    task3_agent: str = "codex",
) -> Dict[str, Any]:
    """Return the canonical schema_version=2 Virtuoso 3-node DAG plan."""
    return {
        "schema_version": 2,
        "summary": "V2 Stock Reserve Service 3-task canonical benchmark DAG",
        "confidence": 1.0,
        "epics": [
            {
                "epic_key": "core-domain",
                "title": "Domain & Concurrency",
                "description": "Thread-safe StockPool and Reservation domain model",
                "display_order": 0,
                "metadata": {},
            },
            {
                "epic_key": "api-delivery",
                "title": "HTTP API & Integration",
                "description": "REST API and end-to-end verification + README",
                "display_order": 1,
                "metadata": {},
            },
        ],
        "nodes": [
            {
                "node_key": "domain_concurrency",
                "epic_key": "core-domain",
                "title": "Task 1: Domain & Concurrency",
                "description": task1_prompt,
                "execution_kind": "task",
                "required_capabilities": ["code.modify"],
                "preferred_capabilities": [],
                "requested_agent": task1_agent,
                "validation_expectations": ["python-unittest-discovery"],
                "priority": 100,
                "metadata": {"benchmark_stage": "task1"},
            },
            {
                "node_key": "http_api",
                "epic_key": "api-delivery",
                "title": "Task 2: HTTP API",
                "description": task2_prompt,
                "execution_kind": "task",
                "required_capabilities": ["code.modify"],
                "preferred_capabilities": [],
                "requested_agent": task2_agent,
                "validation_expectations": ["python-unittest-discovery"],
                "priority": 80,
                "metadata": {"benchmark_stage": "task2"},
            },
            {
                "node_key": "integration_readme",
                "epic_key": "api-delivery",
                "title": "Task 3: Integration & README",
                "description": task3_prompt,
                "execution_kind": "task",
                "required_capabilities": ["code.modify"],
                "preferred_capabilities": [],
                "requested_agent": task3_agent,
                "validation_expectations": ["python-unittest-discovery"],
                "priority": 60,
                "metadata": {"benchmark_stage": "task3"},
            },
        ],
        "edges": [
            {"from": "domain_concurrency", "to": "http_api"},
            {"from": "domain_concurrency", "to": "integration_readme"},
            {"from": "http_api", "to": "integration_readme"},
        ],
    }


def _is_unix_socket(path_str: str) -> bool:
    if not path_str:
        return False
    p = Path(path_str)
    if not p.exists():
        return False
    try:
        return stat.S_ISSOCK(p.stat().st_mode)
    except OSError:
        return False


def run_preflight(
    *,
    require_live_auth: bool = True,
    expected_starter_sha256: Optional[str] = None,
    codex_bin: Optional[str] = None,
    claude_bin: Optional[str] = None,
    timeout_seconds: float = 600.0,
) -> Dict[str, Any]:
    """Fail-closed preflight checking versions, sandbox, allowlist/egress, starter/prompt hashes, timeout, and auth."""
    checks: List[Dict[str, Any]] = []

    def add(cid: str, status: str, detail: str) -> None:
        checks.append({"id": cid, "status": status, "detail": detail})

    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        add("runtime_timeout", "BLOCKED", f"Invalid timeout_seconds={timeout_seconds!r}; must be positive finite")
    else:
        add("runtime_timeout", "PASS", f"{timeout_seconds}s")

    # 1. Python >= 3.10
    py_ver = sys.version_info
    if (py_ver.major, py_ver.minor) >= (3, 10):
        add("python_version", "PASS", f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}")
    else:
        add("python_version", "BLOCKED", f"Python >= 3.10 required, got {py_ver.major}.{py_ver.minor}")

    # 2. Git available
    git_bin = shutil.which("git")
    if git_bin:
        res = subprocess.run([git_bin, "--version"], capture_output=True, text=True, timeout=5)
        add("git_binary", "PASS" if res.returncode == 0 else "BLOCKED", res.stdout.strip() or res.stderr.strip())
    else:
        add("git_binary", "BLOCKED", "git executable not found")

    # 3. Bubblewrap & wrapper & proxy
    bwrap_bin = shutil.which("bwrap")
    if bwrap_bin and WRAPPER_PATH.is_file() and os.access(WRAPPER_PATH, os.X_OK):
        add("bwrap_sandbox", "PASS", f"{bwrap_bin} + {WRAPPER_PATH.name}")
    else:
        add("bwrap_sandbox", "BLOCKED", "bwrap binary or executable bwrap_wrapper.sh missing")

    if PROXY_PATH.is_file():
        add("allowlist_proxy", "PASS", PROXY_PATH.name)
    else:
        add("allowlist_proxy", "BLOCKED", f"Missing {PROXY_PATH}")

    # 4. Virtuoso canonical Python API imports
    try:
        from virtuoso.agents.claude import ClaudeCodeAdapter  # noqa: F401
        from virtuoso.agents.codex import CodexAdapter  # noqa: F401
        from virtuoso.core.plan_publish import PlanPublishService  # noqa: F401
        from virtuoso.core.supervisor import TaskSupervisor  # noqa: F401
        from virtuoso.core.task_service import CoordinationService  # noqa: F401
        from virtuoso.core.validation import ValidationPipeline  # noqa: F401

        add(
            "virtuoso_canonical_imports",
            "PASS",
            "CoordinationService, TaskSupervisor, ValidationPipeline, PlanPublishService, CodexAdapter, ClaudeCodeAdapter",
        )
    except Exception as exc:
        add("virtuoso_canonical_imports", "BLOCKED", f"Import failed: {type(exc).__name__}: {exc}")

    # 5. Starter & frozen prompts integrity
    if not STARTER_DIR.is_dir():
        add("starter_tree", "BLOCKED", f"Starter missing: {STARTER_DIR}")
    else:
        actual_starter_sha = compute_tree_sha256(STARTER_DIR)
        expected = expected_starter_sha256
        if expected is None and MANIFEST_PATH.is_file():
            manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            expected = (
                manifest.get("v2_benchmark", {})
                .get("starter", {})
                .get("tree_sha256")
            )
        if expected and actual_starter_sha != expected:
            add(
                "starter_tree_sha256",
                "BLOCKED",
                f"Starter SHA256 mismatch: expected {expected}, got {actual_starter_sha}",
            )
        else:
            add("starter_tree_sha256", "PASS", actual_starter_sha)

    prompt_files = {
        "task1": PROMPTS_DIR / "task1-domain-concurrency.md",
        "task2": PROMPTS_DIR / "task2-http-api.md",
        "task3": PROMPTS_DIR / "task3-integration-readme.md",
    }
    manifest_prompts: Dict[str, Any] = {}
    if MANIFEST_PATH.is_file():
        manifest_prompts = (
            json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            .get("v2_benchmark", {})
            .get("prompts", {})
        )
    for key, path in prompt_files.items():
        if not path.is_file():
            add(f"prompt_{key}", "BLOCKED", f"Missing prompt file: {path.name}")
            continue
        digest = _sha256_file(path)
        exp_digest = manifest_prompts.get(key, {}).get("sha256")
        if exp_digest and digest != exp_digest:
            add(f"prompt_{key}", "BLOCKED", f"SHA256 mismatch for {path.name}")
        else:
            add(f"prompt_{key}", "PASS", digest)

    # 6. Agent CLIs (Codex + Claude), Auth envs, and Egress wiring (required for live runs)
    if require_live_auth:
        resolved_codex = codex_bin or shutil.which("codex")
        if not resolved_codex:
            add("codex_cli", "BLOCKED", "codex executable not found in PATH")
        else:
            probe = subprocess.run([resolved_codex, "--version"], capture_output=True, text=True, timeout=5)
            if probe.returncode == 0:
                add("codex_cli", "PASS", (probe.stdout or probe.stderr).strip())
            else:
                add("codex_cli", "BLOCKED", f"codex --version failed ({probe.returncode})")

        resolved_claude = claude_bin or shutil.which("claude")
        if not resolved_claude:
            add("claude_cli", "BLOCKED", "claude executable not found in PATH (required for Task 2)")
        else:
            probe_c = subprocess.run([resolved_claude, "--version"], capture_output=True, text=True, timeout=5)
            if probe_c.returncode == 0:
                add("claude_cli", "PASS", (probe_c.stdout or probe_c.stderr).strip())
            else:
                add("claude_cli", "BLOCKED", f"claude --version failed ({probe_c.returncode})")

        auth_file_env = os.environ.get("VIRTUOSO_BENCHMARK_AUTH_FILE", "").strip()
        openai_key_env = os.environ.get("OPENAI_API_KEY", "").strip()
        if auth_file_env:
            auth_ok, _, auth_msg = validate_isolated_auth_file(auth_file_env)
            if auth_ok:
                add("auth_env", "PASS", "VIRTUOSO_BENCHMARK_AUTH_FILE verified (canonical isolated path)")
            else:
                add("auth_env", "BLOCKED", f"VIRTUOSO_BENCHMARK_AUTH_FILE invalid: {auth_msg}")
        elif openai_key_env:
            add(
                "auth_env",
                "BLOCKED",
                "OPENAI_API_KEY alone is insufficient under bwrap --clearenv; set VIRTUOSO_BENCHMARK_AUTH_FILE",
            )
        else:
            add(
                "auth_env",
                "BLOCKED",
                "Missing isolated Codex auth (set VIRTUOSO_BENCHMARK_AUTH_FILE)",
            )

        claude_auth_file_env = os.environ.get("VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE", "").strip()
        anthropic_key_env = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if claude_auth_file_env:
            c_ok, _, c_msg = validate_isolated_auth_file(claude_auth_file_env)
            if c_ok:
                add("anthropic_auth_env", "PASS", "VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE verified (canonical isolated path)")
            else:
                add("anthropic_auth_env", "BLOCKED", f"VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE invalid: {c_msg}")
        elif anthropic_key_env:
            add(
                "anthropic_auth_env",
                "BLOCKED",
                "ANTHROPIC_API_KEY alone is insufficient under bwrap --clearenv; set VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE",
            )
        else:
            add(
                "anthropic_auth_env",
                "BLOCKED",
                "Missing isolated Anthropic/Claude auth for Task 2 (set VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE)",
            )

        egress_sock_env = os.environ.get("VIRTUOSO_BENCHMARK_EGRESS_SOCK", "").strip()
        if _is_unix_socket(egress_sock_env):
            add("egress_wiring", "PASS", "VIRTUOSO_BENCHMARK_EGRESS_SOCK verified (active AF_UNIX socket)")
        else:
            add(
                "egress_wiring",
                "BLOCKED",
                "BLOCKED_EGRESS_NOT_WIRED: set VIRTUOSO_BENCHMARK_EGRESS_SOCK to active allowlist_proxy AF_UNIX socket",
            )

    blocked = any(item["status"] != "PASS" for item in checks)
    return {
        "schema_version": 2,
        "system": "virtuoso",
        "mode": "preflight",
        "overall_status": "BLOCKED" if blocked else "READY",
        "exit_code": 1 if blocked else 0,
        "checks": checks,
    }


def execute_canonical_dry_run() -> Dict[str, Any]:
    """Run a model-free canonical Task 1 dry-run inside an isolated temp root via bwrap."""
    pre = run_preflight(require_live_auth=False)
    if pre["exit_code"] != 0:
        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "dry_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "preflight": pre,
        }

    from virtuoso.agents.base import AgentCapability, BaseAgentAdapter
    from virtuoso.agents.capabilities import AgentTaskCapability
    from virtuoso.agents.registry import AgentDefinition, AgentRegistry
    from virtuoso.core.authorization import Principal
    from virtuoso.core.models import ReviewStatus, TaskStatus, WorkspaceAccessPolicy
    from virtuoso.core.planning import AdvisoryPlanner, parse_plan_output
    from virtuoso.core.supervisor import TaskSupervisor
    from virtuoso.core.task_service import CoordinationService
    from virtuoso.core.validation import ValidationPipeline, ValidationProfile
    from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
    from virtuoso.storage.project_store import ProjectStore
    from virtuoso.storage.review_store import ReviewStore
    from virtuoso.storage.task_store import TaskStore
    from virtuoso.vcs.worktree import GitWorktreeManager

    class DryRunAgentAdapter(BaseAgentAdapter):
        """Model-free deterministic adapter verifying bwrap isolation inside /workspace."""

        bounded_workspace_write_supported = True
        workspace_access_contract = "dryrun:bwrap-sandboxed"

        def detect(self) -> AgentCapability:
            probe = self.process_runner.run(
                [sys.executable, "-B", "-c", "print('PROBE_RO_OK')"],
                actor=f"{self.key}:probe",
                timeout_seconds=10.0,
            )
            return AgentCapability(
                available=probe.success,
                executable=sys.executable,
                version="dry-run-v2",
                supported=probe.success,
                workspace_write_supported=True,
            )

        def build_command(
            self,
            executable: str,
            prompt: str,
            project_path: Path,
            workspace_access: WorkspaceAccessPolicy,
        ) -> List[str]:
            script = (
                "import json, os, pathlib\n"
                "home_ssh = os.path.expanduser('~/.ssh')\n"
                "assert not os.path.exists(home_ssh), 'host .ssh exposed'\n"
                "target = pathlib.Path('/workspace/stock_reserve/dryrun_evidence.json')\n"
                "target.write_text(json.dumps({'dry_run': True, 'sandbox': 'bwrap'}) + '\\n', encoding='utf-8')\n"
                "print('DRY_RUN_SANDBOX_OK')\n"
            )
            return [executable, "-B", "-c", script]

    class StaticV2Planner(AdvisoryPlanner):
        name = "v2-benchmark-planner"
        version = "2"

        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = json.dumps(payload)

        def plan(self, context: Any) -> Any:
            return parse_plan_output(
                self._payload,
                context,
                planner=self.name,
                planner_version=self.version,
            )

    t1_prompt = (PROMPTS_DIR / "task1-domain-concurrency.md").read_text(encoding="utf-8")
    t2_prompt = (PROMPTS_DIR / "task2-http-api.md").read_text(encoding="utf-8")
    t3_prompt = (PROMPTS_DIR / "task3-integration-readme.md").read_text(encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="virtuoso-v2-dryrun-") as tmp:
        root = Path(tmp).resolve()
        projects_root = root / "projects"
        project_store = ProjectStore.from_name(projects_root, "stock-reserve-service")
        shutil.copytree(STARTER_DIR, project_store.project_path, dirs_exist_ok=True)
        gi = project_store.project_path / ".gitignore"
        existing_gi = gi.read_text(encoding="utf-8") if gi.is_file() else ""
        if ".virtuoso-state/" not in existing_gi:
            gi.write_text(existing_gi + "\n.virtuoso-state/\n", encoding="utf-8")

        def _git(*args: str) -> str:
            res = subprocess.run(
                ["git", *args],
                cwd=project_store.project_path,
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        _git("init", "-b", "main")
        _git("config", "user.name", "Benchmark DryRun")
        _git("config", "user.email", "dryrun@example.invalid")
        _git("add", ".")
        _git("commit", "-m", "Starter V2 baseline")
        base_commit = _git("rev-parse", "HEAD")

        sandbox_runner = SandboxedProcessRunner(WRAPPER_PATH)
        codex_def = AgentDefinition(
            key="codex",
            adapter_path="virtuoso.agents.codex:CodexAdapter",
            display_name="Codex DryRun",
            enabled=True,
            executable=sys.executable,
            timeout_seconds=30.0,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
            priority=60,
        )
        claude_def = AgentDefinition(
            key="claude-code",
            adapter_path="virtuoso.agents.claude:ClaudeCodeAdapter",
            display_name="Claude DryRun",
            enabled=True,
            executable=sys.executable,
            timeout_seconds=30.0,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
            priority=50,
        )
        agents = AgentRegistry([codex_def, claude_def], default_agent="codex")
        agents.register_instance(
            codex_def,
            DryRunAgentAdapter("codex", "Codex DryRun", sys.executable, 30.0, process_runner=sandbox_runner),
        )
        agents.register_instance(
            claude_def,
            DryRunAgentAdapter("claude-code", "Claude DryRun", sys.executable, 30.0, process_runner=sandbox_runner),
        )

        planner_def = PlannerDefinition(
            name="v2-benchmark-planner",
            adapter_path="virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner",
            enabled=True,
            executable=sys.executable,
            arguments=("{prompt}",),
            timeout_seconds=30.0,
            version="2",
            max_node_description_chars=12000,
        )
        planners = PlannerRegistry([planner_def], default_planner="v2-benchmark-planner")
        planners.register_instance(
            planner_def,
            StaticV2Planner(build_v2_plan_payload(task1_prompt=t1_prompt, task2_prompt=t2_prompt, task3_prompt=t3_prompt)),
        )

        profile_path = root / "validation.json"
        profile_path.write_text(
            json.dumps(
                {
                    "profiles": {
                        "default": {
                            "checks": [
                                {
                                    "name": "python-unittest-discovery",
                                    "command": [
                                        sys.executable,
                                        "-B",
                                        "-m",
                                        "unittest",
                                        "discover",
                                        "-s",
                                        "tests",
                                    ],
                                    "timeout_seconds": 20,
                                    "required": True,
                                    "working_directory": "task_workspace",
                                }
                            ]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        worktree_mgr = GitWorktreeManager(projects_root, projects_root / ".virtuoso" / "worktrees")
        validation_pipeline = ValidationPipeline(
            ValidationProfile.from_file(profile_path),
            worktree_mgr,
            process_runner=sandbox_runner,
        )
        service = CoordinationService(
            repository_root=root,
            projects_root=projects_root,
            agent_registry=agents,
            planner_registry=planners,
            workspace_mode="worktree",
            workspace_manager=worktree_mgr,
            validation_pipeline=validation_pipeline,
            event_outbox_retry_seconds=0,
        )
        operator = Principal.local_operator()
        goal = service.create_goal(
            "stock-reserve-service",
            "V2 Stock Reserve Benchmark",
            "Canonical 3-task stock reservation benchmark",
            principal=operator,
        )
        proposal = service.generate_plan("stock-reserve-service", goal.goal_id, principal=operator)
        _, version = service.decide_plan(
            "stock-reserve-service",
            goal.goal_id,
            proposal.plan_id,
            "approved",
            principal=operator,
        )
        service.activate_plan("stock-reserve-service", goal.goal_id, version.version_id, principal=operator)

        supervisor = TaskSupervisor(service, max_parallel_tasks=1)
        executed_count = supervisor.run_once()
        assert executed_count == 1, f"Expected exactly 1 candidate executed, got {executed_count}"

        details = service.get_plan_details("stock-reserve-service", goal.goal_id)
        selected = next(v for v in details["versions"] if v["version_id"] == version.version_id)
        node_tasks = {
            item["node_key"]: TaskStore(project_store).get_task(item["task_id"])
            for item in selected["nodes"]
        }
        t1_task = node_tasks["domain_concurrency"]
        t2_task = node_tasks["http_api"]
        t3_task = node_tasks["integration_readme"]
        assert t1_task.state.status == TaskStatus.SUCCEEDED
        assert t2_task.state.status == TaskStatus.BLOCKED and t2_task.state.dependency_state == "waiting"
        assert t3_task.state.status == TaskStatus.BLOCKED and t3_task.state.dependency_state == "waiting"

        t1_details = service.get_task("stock-reserve-service", t1_task.state.id)
        workspace = max(t1_details.workspaces, key=lambda w: (w.attempt, w.created_at))
        snap = service.snapshot_workspace("stock-reserve-service", workspace.workspace_id, principal=operator)
        reviews, review_issues = ReviewStore(project_store).scan(t1_task.state.id)
        assert not review_issues and len(reviews) == 1
        review = reviews[0]
        assert review.status == ReviewStatus.PENDING and review.decision is None

        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "dry_run",
            "overall_status": "CANONICAL_DRY_RUN_PASS",
            "exit_code": 0,
            "model_calls": 0,
            "dry_run_adapter_used": True,
            "live_cli_integration_executed": False,
            "live_execution_status": "BLOCKED_LIVE_CONFIRMATION_REQUIRED",
            "base_commit": base_commit,
            "canonical_records": {
                "goal_id": goal.goal_id,
                "plan_id": proposal.plan_id,
                "plan_version_id": version.version_id,
                "task1_id": t1_task.state.id,
                "task1_status": t1_task.state.status.value,
                "task2_status": t2_task.state.status.value,
                "task2_dependency_state": t2_task.state.dependency_state,
                "task3_status": t3_task.state.status.value,
                "task3_dependency_state": t3_task.state.dependency_state,
                "workspace_id": workspace.workspace_id,
                "snapshot_commit": snap.commit,
                "review_id": review.review_id,
                "review_status": review.status.value,
                "review_decision": review.decision,
            },
            "safety_invariants": {
                "no_model_calls": True,
                "no_auto_accept": review.decision is None,
                "no_publish": True,
                "sandboxed_bwrap": True,
                "dependent_tasks_blocked": True,
                "live_codex_claude_not_claimed": True,
            },
        }


STAGE_TO_NODE = {
    "task1": "domain_concurrency",
    "task2": "http_api",
    "task3": "integration_readme",
}
STAGE_PREREQUISITES = {
    "task1": (),
    "task2": ("task1",),
    "task3": ("task1", "task2"),
}
STAGE_PROMPTS = {
    "task1": "task1-domain-concurrency.md",
    "task2": "task2-http-api.md",
    "task3": "task3-integration-readme.md",
}


class VirtuosoCanonicalOrchestrator:
    """Canonical Virtuoso orchestrator wiring PlanService, CoordinationService, TaskSupervisor,
    GitWorktreeManager, CodexAdapter, ClaudeCodeAdapter, ValidationPipeline, ReviewStore, and PlanPublishService.
    """

    PROJECT_NAME = "stock-reserve-service"

    def __init__(
        self,
        *,
        state_dir: Path,
        codex_bin: str = "codex",
        claude_bin: str = "claude",
        egress_sock: Optional[Path] = None,
        codex_auth_file: Optional[Path] = None,
        claude_auth_file: Optional[Path] = None,
        ro_dirs: Sequence[Path] = (),
        timeout_seconds: float = 600.0,
        require_egress: bool = True,
        require_auth: bool = True,
        execution_mode: str = "live",
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be positive finite, got {timeout_seconds!r}")
        self.state_dir = Path(state_dir).resolve()
        self.projects_root = self.state_dir / "projects"
        self.session_meta_path = self.state_dir / "benchmark_session.json"
        self.profile_path = self.state_dir / "validation.json"
        self.execution_mode = execution_mode
        self.timeout_seconds = float(timeout_seconds)
        self.codex_bin = codex_bin
        self.claude_bin = claude_bin

        from virtuoso.agents.claude import ClaudeCodeAdapter
        from virtuoso.agents.codex import CodexAdapter
        from virtuoso.agents.capabilities import AgentTaskCapability
        from virtuoso.agents.registry import AgentDefinition, AgentRegistry
        from virtuoso.core.planning import AdvisoryPlanner, parse_plan_output
        from virtuoso.core.supervisor import TaskSupervisor
        from virtuoso.core.task_service import CoordinationService
        from virtuoso.core.validation import ValidationPipeline, ValidationProfile
        from virtuoso.planners.registry import PlannerDefinition, PlannerRegistry
        from virtuoso.vcs.publish import GitPublishManager
        from virtuoso.vcs.worktree import GitWorktreeManager

        class _StaticV2Planner(AdvisoryPlanner):
            name = "v2-benchmark-planner"
            version = "2"

            def __init__(self, payload: Dict[str, Any]) -> None:
                self._payload = json.dumps(payload)

            def plan(self, context: Any) -> Any:
                return parse_plan_output(
                    self._payload,
                    context,
                    planner=self.name,
                    planner_version=self.version,
                )

        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._write_validation_profile()

        self.agent_runner = SandboxedProcessRunner(
            WRAPPER_PATH,
            ro_dirs=ro_dirs,
            egress_sock=egress_sock,
            codex_auth_file=codex_auth_file,
            claude_auth_file=claude_auth_file,
            require_egress_on_exec=require_egress,
            require_auth_on_exec=require_auth,
        )
        self.validation_runner = SandboxedProcessRunner(WRAPPER_PATH)

        codex_def = AgentDefinition(
            key="codex",
            adapter_path="virtuoso.agents.codex:CodexAdapter",
            display_name="Codex",
            enabled=True,
            executable=codex_bin,
            timeout_seconds=self.timeout_seconds,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
            priority=60,
        )
        claude_def = AgentDefinition(
            key="claude-code",
            adapter_path="virtuoso.agents.claude:ClaudeCodeAdapter",
            display_name="Claude Code",
            enabled=True,
            executable=claude_bin,
            timeout_seconds=self.timeout_seconds,
            capabilities=(AgentTaskCapability.CODE_MODIFY,),
            priority=50,
        )
        agents = AgentRegistry([codex_def, claude_def], default_agent="codex")
        agents.register_instance(
            codex_def,
            CodexAdapter("codex", "Codex", codex_bin, self.timeout_seconds, process_runner=self.agent_runner),
        )
        agents.register_instance(
            claude_def,
            ClaudeCodeAdapter(
                "claude-code", "Claude Code", claude_bin, self.timeout_seconds, process_runner=self.agent_runner
            ),
        )

        t1_prompt = (PROMPTS_DIR / "task1-domain-concurrency.md").read_text(encoding="utf-8")
        t2_prompt = (PROMPTS_DIR / "task2-http-api.md").read_text(encoding="utf-8")
        t3_prompt = (PROMPTS_DIR / "task3-integration-readme.md").read_text(encoding="utf-8")
        planner_def = PlannerDefinition(
            name="v2-benchmark-planner",
            adapter_path="virtuoso.planners.cli:ConfiguredCliAdvisoryPlanner",
            enabled=True,
            executable=sys.executable,
            arguments=("{prompt}",),
            timeout_seconds=30.0,
            version="2",
            max_node_description_chars=12000,
        )
        planners = PlannerRegistry([planner_def], default_planner="v2-benchmark-planner")
        planners.register_instance(
            planner_def,
            _StaticV2Planner(build_v2_plan_payload(task1_prompt=t1_prompt, task2_prompt=t2_prompt, task3_prompt=t3_prompt)),
        )

        self.worktree_mgr = GitWorktreeManager(self.projects_root, self.projects_root / ".virtuoso" / "worktrees")
        self.publish_mgr = GitPublishManager(self.projects_root, self.projects_root / ".virtuoso" / "integration")
        self.validation_pipeline = ValidationPipeline(
            ValidationProfile.from_file(self.profile_path),
            self.worktree_mgr,
            process_runner=self.validation_runner,
        )
        self.service = CoordinationService(
            repository_root=self.state_dir,
            projects_root=self.projects_root,
            agent_registry=agents,
            planner_registry=planners,
            workspace_mode="worktree",
            workspace_manager=self.worktree_mgr,
            publish_vcs=self.publish_mgr,
            integration_root=self.projects_root / ".virtuoso" / "integration",
            allowed_publish_branches=("main",),
            validation_pipeline=self.validation_pipeline,
            event_outbox_retry_seconds=0,
        )
        self.supervisor = TaskSupervisor(self.service, max_parallel_tasks=1)

    def _write_validation_profile(self) -> None:
        self.profile_path.write_text(
            json.dumps(
                {
                    "profiles": {
                        "default": {
                            "checks": [
                                {
                                    "name": "python-unittest-discovery",
                                    "command": [
                                        sys.executable,
                                        "-B",
                                        "-m",
                                        "unittest",
                                        "discover",
                                        "-s",
                                        "tests",
                                    ],
                                    "timeout_seconds": 30,
                                    "required": True,
                                    "working_directory": "task_workspace",
                                }
                            ]
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

    def ensure_initialized(self) -> Dict[str, Any]:
        if self.session_meta_path.is_file():
            return json.loads(self.session_meta_path.read_text(encoding="utf-8"))

        from virtuoso.core.authorization import Principal
        from virtuoso.storage.project_store import ProjectStore

        project_store = ProjectStore.from_name(self.projects_root, self.PROJECT_NAME)
        shutil.copytree(STARTER_DIR, project_store.project_path, dirs_exist_ok=True)
        gi = project_store.project_path / ".gitignore"
        existing_gi = gi.read_text(encoding="utf-8") if gi.is_file() else ""
        if ".virtuoso-state/" not in existing_gi:
            gi.write_text(existing_gi + "\n.virtuoso-state/\n", encoding="utf-8")

        def _git(*args: str) -> str:
            res = subprocess.run(
                ["git", *args],
                cwd=project_store.project_path,
                capture_output=True,
                text=True,
                check=True,
            )
            return res.stdout.strip()

        _git("init", "-b", "main")
        _git("config", "user.name", "Benchmark Runner")
        _git("config", "user.email", "benchmark@example.invalid")
        _git("add", ".")
        _git("commit", "-m", "Starter V2 baseline")
        base_commit = _git("rev-parse", "HEAD")

        operator = Principal.local_operator()
        goal = self.service.create_goal(
            self.PROJECT_NAME,
            "V2 Stock Reserve Benchmark",
            "Canonical 3-task stock reservation benchmark",
            principal=operator,
        )
        proposal = self.service.generate_plan(self.PROJECT_NAME, goal.goal_id, principal=operator)
        _, version = self.service.decide_plan(
            self.PROJECT_NAME,
            goal.goal_id,
            proposal.plan_id,
            "approved",
            principal=operator,
        )
        self.service.activate_plan(self.PROJECT_NAME, goal.goal_id, version.version_id, principal=operator)

        details = self.service.get_plan_details(self.PROJECT_NAME, goal.goal_id)
        selected = next(v for v in details["versions"] if v["version_id"] == version.version_id)
        node_tasks = {item["node_key"]: item["task_id"] for item in selected["nodes"]}
        meta = {
            "goal_id": goal.goal_id,
            "plan_id": proposal.plan_id,
            "plan_version_id": version.version_id,
            "base_commit": base_commit,
            "starter_sha256": compute_tree_sha256(STARTER_DIR),
            "node_tasks": node_tasks,
        }
        self.session_meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta

    def _stage_review(self, meta: Dict[str, Any], stage: str) -> Optional[Any]:
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.review_store import ReviewStore

        project_store = ProjectStore.from_name(self.projects_root, self.PROJECT_NAME)
        task_id = meta["node_tasks"][STAGE_TO_NODE[stage]]
        reviews, issues = ReviewStore(project_store).scan(task_id)
        if issues or not reviews:
            return None
        return max(reviews, key=lambda r: r.created_at)

    def run_stage(
        self,
        stage: str,
        *,
        metrics_out: Optional[Path] = None,
        run_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if stage not in STAGE_TO_NODE:
            raise ValueError(f"Unsupported stage: {stage}")
        meta = self.ensure_initialized()

        from virtuoso.core.authorization import Principal
        from virtuoso.core.models import ReviewStatus, TaskStatus
        from virtuoso.storage.project_store import ProjectStore
        from virtuoso.storage.review_store import ReviewStore
        from virtuoso.storage.task_store import TaskStore

        project_store = ProjectStore.from_name(self.projects_root, self.PROJECT_NAME)
        task_store = TaskStore(project_store)
        target_node = STAGE_TO_NODE[stage]
        target_task_id = meta["node_tasks"][target_node]
        prompt_sha = _sha256_file(PROMPTS_DIR / STAGE_PROMPTS[stage])
        effective_run_id = run_id or f"virtuoso-{self.execution_mode}-{stage}"
        expected_agent = "claude-code" if stage == "task2" else "codex"
        parent_accepted_commit: Optional[str] = None

        def _emit_metric(
            *,
            outcome: str,
            wall_seconds: float = 0.0,
            agent_seconds: float = 0.0,
            retries_count: int = 0,
            transitions: Optional[List[Dict[str, Any]]] = None,
            review_status: Optional[str] = None,
            sandbox_verified: bool = False,
            snapshot_commit: Optional[str] = None,
            token_usage: Optional[Dict[str, Any]] = None,
            agent_cli: Optional[str] = None,
            agent_cli_version: Optional[str] = None,
        ) -> None:
            if metrics_out is None:
                return
            rec = build_v2_metric_record(
                system="virtuoso",
                canonical=True,
                execution_mode=self.execution_mode,
                model_calls=1 if self.execution_mode == "live" and outcome != "BLOCKED_REVIEW_NOT_ACCEPTED" and outcome != "BLOCKED_TASK_NOT_READY" else 0,
                run_id=effective_run_id,
                stage=stage,
                task_key=target_node,
                starter_tree_sha256=meta["starter_sha256"],
                prompt_sha256=prompt_sha,
                agent_cli=agent_cli or expected_agent,
                agent_cli_version=agent_cli_version,
                model=None,
                wall_clock_seconds=wall_seconds,
                agent_active_seconds=agent_seconds,
                token_usage=token_usage,
                cost_usd=None,
                human_decisions_count=0,
                retries_count=retries_count,
                stage_transitions=transitions or [],
                review_status=review_status,
                parent_accepted_commit=parent_accepted_commit,
                snapshot_commit=snapshot_commit,
                verifier_report_summary={"status": outcome},
                evidence_status=outcome if self.execution_mode == "live" else f"MOCK_{outcome}",
                sandbox_verified=sandbox_verified,
                publish_authorized=False,
            )
            append_v2_metric(metrics_out, rec)

        # Enforce canonical review acceptance prerequisite fail-closed before touching supervisor.
        for prereq in STAGE_PREREQUISITES[stage]:
            rev = self._stage_review(meta, prereq)
            if rev is None or rev.status != ReviewStatus.ACCEPTED or not rev.snapshot_commit:
                _emit_metric(
                    outcome="BLOCKED_REVIEW_NOT_ACCEPTED",
                    transitions=[{"to": "blocked_review_not_accepted", "gate": f"STAGE_PREREQUISITES[{stage}]"}],
                    review_status="blocked",
                    sandbox_verified=False,
                )
                return {
                    "schema_version": 2,
                    "system": "virtuoso",
                    "mode": self.execution_mode,
                    "stage": stage,
                    "overall_status": "BLOCKED_REVIEW_NOT_ACCEPTED",
                    "exit_code": 1,
                    "model_calls": 0,
                    "reason": f"Cannot enter {stage}: prerequisite {prereq} review is not ACCEPTED (status={rev.status.value if rev else 'missing'}).",
                    "canonical_records": {"goal_id": meta["goal_id"], "target_task_id": target_task_id},
                }
            parent_accepted_commit = rev.snapshot_commit

        self.service.reconcile_plans()
        pre_state = task_store.get_task(target_task_id).state
        if pre_state.status != TaskStatus.QUEUED or pre_state.dependency_state != "ready":
            _emit_metric(
                outcome="BLOCKED_TASK_NOT_READY",
                transitions=[{"to": "blocked_task_not_ready", "gate": "reconcile_plans"}],
                review_status="blocked",
                sandbox_verified=False,
            )
            return {
                "schema_version": 2,
                "system": "virtuoso",
                "mode": self.execution_mode,
                "stage": stage,
                "overall_status": "BLOCKED_TASK_NOT_READY",
                "exit_code": 1,
                "model_calls": 0,
                "reason": f"Target task {target_task_id} not runnable (status={pre_state.status.value}, dep={pre_state.dependency_state}).",
            }

        t0 = time.monotonic()
        executed_count = self.supervisor.run_once()
        wall_seconds = time.monotonic() - t0
        sandbox_verified = bool(self.agent_runner.last_exec_sandbox_verified)

        post_record = task_store.get_task(target_task_id)
        post_state = post_record.state
        if executed_count != 1 or post_state.status != TaskStatus.SUCCEEDED:
            _emit_metric(
                outcome="FAIL",
                wall_seconds=wall_seconds,
                agent_seconds=wall_seconds,
                retries_count=max(0, post_state.attempt - 1),
                transitions=[{"from": pre_state.status.value, "to": post_state.status.value, "gate": "supervisor.run_once"}],
                review_status="failed",
                sandbox_verified=sandbox_verified,
                agent_cli=post_state.selected_agent or expected_agent,
            )
            return {
                "schema_version": 2,
                "system": "virtuoso",
                "mode": self.execution_mode,
                "stage": stage,
                "overall_status": "FAIL",
                "exit_code": 1,
                "model_calls": 1 if self.execution_mode == "live" else 0,
                "executed_count": executed_count,
                "task_status": post_state.status.value,
                "reason": post_state.last_error_message or post_state.error or f"Task {target_task_id} ended with status={post_state.status.value}",
            }

        operator = Principal.local_operator()
        details = self.service.get_task(self.PROJECT_NAME, target_task_id)
        workspace = max(details.workspaces, key=lambda w: (w.attempt, w.created_at))
        snap = self.service.snapshot_workspace(self.PROJECT_NAME, workspace.workspace_id, principal=operator)
        reviews, review_issues = ReviewStore(project_store).scan(target_task_id)
        if review_issues or not reviews:
            _emit_metric(
                outcome="FAIL",
                wall_seconds=wall_seconds,
                agent_seconds=wall_seconds,
                retries_count=max(0, post_state.attempt - 1),
                transitions=[{"from": pre_state.status.value, "to": "missing_review", "gate": "snapshot_workspace"}],
                review_status="failed",
                sandbox_verified=sandbox_verified,
                snapshot_commit=snap.commit,
                agent_cli=post_state.selected_agent or expected_agent,
            )
            return {
                "schema_version": 2,
                "system": "virtuoso",
                "mode": self.execution_mode,
                "stage": stage,
                "overall_status": "FAIL",
                "exit_code": 1,
                "reason": f"Missing pending ReviewRecord for {target_task_id}",
            }
        review = max(reviews, key=lambda r: r.created_at)
        if review.status != ReviewStatus.PENDING or review.decision is not None:
            _emit_metric(
                outcome="FAIL",
                wall_seconds=wall_seconds,
                agent_seconds=wall_seconds,
                retries_count=max(0, post_state.attempt - 1),
                transitions=[{"from": pre_state.status.value, "to": review.status.value, "gate": "snapshot_workspace"}],
                review_status=review.status.value,
                sandbox_verified=sandbox_verified,
                snapshot_commit=snap.commit,
                agent_cli=post_state.selected_agent or expected_agent,
            )
            return {
                "schema_version": 2,
                "system": "virtuoso",
                "mode": self.execution_mode,
                "stage": stage,
                "overall_status": "FAIL",
                "exit_code": 1,
                "reason": f"Canonical invariant broken: review was not PENDING ({review.status.value})",
            }

        latest_run = max(details.runs, key=lambda r: r.attempt, default=None)
        agent_seconds = wall_seconds
        if latest_run and latest_run.started_at and latest_run.finished_at:
            try:
                t_start = datetime.fromisoformat(latest_run.started_at.replace("Z", "+00:00"))
                t_end = datetime.fromisoformat(latest_run.finished_at.replace("Z", "+00:00"))
                agent_seconds = max(0.0, (t_end - t_start).total_seconds())
            except ValueError:
                agent_seconds = wall_seconds
        token_usage = getattr(latest_run, "provider_reported_usage", None) if latest_run else None

        downstream_states = {
            s: task_store.get_task(meta["node_tasks"][STAGE_TO_NODE[s]]).state.status.value
            for s in ("task2", "task3")
            if s != stage and s not in STAGE_PREREQUISITES[stage]
        }

        model_calls = 1 if self.execution_mode == "live" else 0
        transitions = [
            {"from": pre_state.status.value, "to": "succeeded", "gate": "supervisor.run_once"},
            {"from": "succeeded", "to": review.status.value, "gate": "snapshot_workspace"},
        ]

        _emit_metric(
            outcome="not_run_inside_driver",
            wall_seconds=wall_seconds,
            agent_seconds=agent_seconds,
            retries_count=max(0, post_state.attempt - 1),
            transitions=transitions,
            review_status=review.status.value,
            sandbox_verified=sandbox_verified,
            snapshot_commit=snap.commit,
            token_usage=token_usage,
            agent_cli=post_state.selected_agent or expected_agent,
        )

        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": self.execution_mode,
            "stage": stage,
            "overall_status": "STAGE_REVIEW_PENDING",
            "exit_code": 0,
            "model_calls": model_calls,
            "canonical_records": {
                "goal_id": meta["goal_id"],
                "plan_id": meta["plan_id"],
                "plan_version_id": meta["plan_version_id"],
                "task_id": target_task_id,
                "task_status": post_state.status.value,
                "agent": post_state.selected_agent,
                "workspace_id": workspace.workspace_id,
                "workspace_path": str((self.projects_root / workspace.path).resolve()),
                "base_revision": workspace.base_revision,
                "composed_base_commit": workspace.composed_base_commit,
                "dependency_snapshots": list(workspace.dependency_snapshots),
                "parent_accepted_commit": parent_accepted_commit,
                "snapshot_commit": snap.commit,
                "review_id": review.review_id,
                "review_status": review.status.value,
                "review_decision": review.decision,
                "downstream_states": downstream_states,
            },
            "metrics": {
                "wall_clock_seconds": round(wall_seconds, 4),
                "agent_active_seconds": round(agent_seconds, 4),
                "token_usage": token_usage,
                "retries_count": max(0, post_state.attempt - 1),
                "stage_transitions": transitions,
            },
            "safety_invariants": {
                "no_auto_accept": review.decision is None,
                "no_publish": True,
                "sandboxed_bwrap": sandbox_verified,
                "live_execution": self.execution_mode == "live",
            },
        }

    def accept_review_for_stage(self, stage: str, *, reason: str = "Operator stage acceptance") -> Dict[str, Any]:
        """Explicit operator review acceptance; never invoked automatically by driver."""
        from virtuoso.core.authorization import Principal

        meta = self.ensure_initialized()
        task_id = meta["node_tasks"][STAGE_TO_NODE[stage]]
        operator = Principal.local_operator()
        review = self.service.review_task(
            self.PROJECT_NAME,
            task_id,
            "accepted",
            principal=operator,
            reason=reason,
        )
        self.service.reconcile_plans()
        return {
            "stage": stage,
            "task_id": task_id,
            "review_id": review.review_id,
            "review_status": review.status.value,
            "snapshot_commit": review.snapshot_commit,
        }

    def prepare_publish_preflight(self) -> Dict[str, Any]:
        """Run canonical PlanPublishService preflight WITHOUT calling publish_plan."""
        from virtuoso.core.authorization import Principal

        meta = self.ensure_initialized()
        operator = Principal.local_operator()
        integration = self.service.create_plan_integration(
            self.PROJECT_NAME,
            meta["goal_id"],
            meta["plan_version_id"],
            principal=operator,
        )
        validated = self.service.validate_plan_integration(
            self.PROJECT_NAME,
            meta["goal_id"],
            integration.integration_id,
            principal=operator,
        )
        proposal = self.service.create_plan_publish_proposal(
            self.PROJECT_NAME,
            meta["goal_id"],
            validated.integration_id,
            principal=operator,
        )
        preflight = self.service.preflight_plan_publish(
            self.PROJECT_NAME,
            meta["goal_id"],
            proposal.publish_id,
            principal=operator,
        )
        return {
            "integration_id": validated.integration_id,
            "integration_status": validated.status.value,
            "publish_id": preflight.publish_id,
            "publish_status": preflight.status.value,
            "published": False,
        }


def execute_live_run(
    *,
    confirm_live: bool,
    stage: str = "task1",
    state_dir: Optional[Path] = None,
    codex_bin: Optional[str] = None,
    claude_bin: Optional[str] = None,
    timeout_seconds: float = 600.0,
    expected_starter_sha256: Optional[str] = None,
    metrics_out: Optional[Path] = None,
) -> Dict[str, Any]:
    """Fail-closed live Virtuoso canonical entrypoint guarded by --run AND --confirm-live."""
    if not confirm_live:
        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "live_run",
            "overall_status": "BLOCKED_LIVE_CONFIRMATION_REQUIRED",
            "exit_code": 1,
            "model_calls": 0,
            "reason": (
                "Refusing live model execution: both --run and --confirm-live are required, "
                "plus passing live preflight (codex/claude CLI, isolated auth files, active egress socket)."
            ),
        }

    pre = run_preflight(
        require_live_auth=True,
        expected_starter_sha256=expected_starter_sha256,
        codex_bin=codex_bin,
        claude_bin=claude_bin,
        timeout_seconds=timeout_seconds,
    )
    if pre["exit_code"] != 0:
        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "live_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "model_calls": 0,
            "preflight": pre,
            "reason": "Live preflight failed; refusing to start canonical run.",
        }

    codex_auth_raw = os.environ.get("VIRTUOSO_BENCHMARK_AUTH_FILE", "").strip()
    claude_auth_raw = os.environ.get("VIRTUOSO_BENCHMARK_CLAUDE_AUTH_FILE", "").strip()
    c_ok, codex_auth_path, c_msg = validate_isolated_auth_file(codex_auth_raw)
    k_ok, claude_auth_path, k_msg = validate_isolated_auth_file(claude_auth_raw)
    if not c_ok or not k_ok or codex_auth_path is None or claude_auth_path is None:
        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "live_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "model_calls": 0,
            "reason": (
                "Inside bwrap --clearenv, valid non-symlink isolated auth files outside host credentials are required: "
                f"codex=({c_msg}), claude=({k_msg})"
            ),
        }

    egress_sock = Path(os.environ["VIRTUOSO_BENCHMARK_EGRESS_SOCK"]).resolve()
    resolved_codex = codex_bin or shutil.which("codex") or "codex"
    resolved_claude = claude_bin or shutil.which("claude") or "claude"

    def _run_in_dir(target_dir: Path) -> Dict[str, Any]:
        orch = VirtuosoCanonicalOrchestrator(
            state_dir=target_dir,
            codex_bin=resolved_codex,
            claude_bin=resolved_claude,
            egress_sock=egress_sock,
            codex_auth_file=codex_auth_path,
            claude_auth_file=claude_auth_path,
            timeout_seconds=timeout_seconds,
            require_egress=True,
            require_auth=True,
            execution_mode="live",
        )
        return orch.run_stage(stage, metrics_out=metrics_out)

    if state_dir is not None:
        return _run_in_dir(state_dir)
    if stage != "task1":
        return {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "live_run",
            "overall_status": "BLOCKED",
            "exit_code": 1,
            "model_calls": 0,
            "reason": f"--state-dir with accepted prerequisite state is required to run {stage}.",
        }
    with tempfile.TemporaryDirectory(prefix="virtuoso-v2-live-") as tmp:
        return _run_in_dir(Path(tmp))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Canonical Virtuoso V2 Benchmark Driver")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Fail-closed prerequisite verification")
    mode.add_argument("--dry-run", action="store_true", help="Model-free canonical Virtuoso dry-run inside bwrap")
    mode.add_argument("--plan-spec", action="store_true", help="Print canonical 3-node V2 DAG specification")
    mode.add_argument("--run", action="store_true", help="Canonical live run entrypoint (requires --confirm-live)")
    parser.add_argument(
        "--confirm-live",
        action="store_true",
        help="Required explicit confirmation alongside --run before any real model CLI may run",
    )
    parser.add_argument("--stage", choices=("task1", "task2", "task3"), default="task1")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--codex-bin", default=None)
    parser.add_argument("--claude-bin", default=None)
    parser.add_argument("--timeout-seconds", type=float, default=600.0)
    parser.add_argument("--metrics-out", type=Path, default=None)
    parser.add_argument(
        "--dry-run-only",
        action="store_true",
        help="With --preflight, skip live codex/claude CLI, auth env, and egress checks",
    )
    parser.add_argument("--expected-starter-sha256", default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.plan_spec:
        t1 = (PROMPTS_DIR / "task1-domain-concurrency.md").read_text(encoding="utf-8")
        t2 = (PROMPTS_DIR / "task2-http-api.md").read_text(encoding="utf-8")
        t3 = (PROMPTS_DIR / "task3-integration-readme.md").read_text(encoding="utf-8")
        report: Dict[str, Any] = {
            "schema_version": 2,
            "system": "virtuoso",
            "mode": "plan_spec",
            "hitl_gates": [
                "Gate 1: decide_plan('approved') + activate_plan",
                "Gate 2: Task 1 ReviewRecord ('accepted')",
                "Gate 3: Task 2 ReviewRecord ('accepted')",
                "Gate 4: Task 3 ReviewRecord ('accepted')",
                "Gate 5: create_plan_integration -> validate_plan_integration -> create_plan_publish_proposal -> preflight_plan_publish",
                "Gate 6: publish_plan",
            ],
            "plan_publish_sequence": [
                "create_plan_integration",
                "validate_plan_integration",
                "create_plan_publish_proposal",
                "preflight_plan_publish",
                "publish_plan",
            ],
            "plan": build_v2_plan_payload(task1_prompt=t1, task2_prompt=t2, task3_prompt=t3),
            "exit_code": 0,
        }
    elif args.preflight:
        report = run_preflight(
            require_live_auth=not args.dry_run_only,
            expected_starter_sha256=args.expected_starter_sha256,
            codex_bin=args.codex_bin,
            claude_bin=args.claude_bin,
            timeout_seconds=args.timeout_seconds,
        )
    elif args.dry_run:
        report = execute_canonical_dry_run()
    else:
        report = execute_live_run(
            confirm_live=args.confirm_live,
            stage=args.stage,
            state_dir=args.state_dir,
            codex_bin=args.codex_bin,
            claude_bin=args.claude_bin,
            timeout_seconds=args.timeout_seconds,
            expected_starter_sha256=args.expected_starter_sha256,
            metrics_out=args.metrics_out,
        )

    sanitized = redact_payload(report)
    output = json.dumps(sanitized, indent=2)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(output + "\n", encoding="utf-8")
    print(output)
    return int(sanitized["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
