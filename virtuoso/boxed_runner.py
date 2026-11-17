"""Commands an agent can influence, run in the agent box when it is required.

``BoxedProcessRunner`` is a ProcessRunner for the commands besides the agent
itself that run model-written or agent-written code: validation checks
(the task worktree is theirs to build and test), plugin scripts, and the
advisory CLIs (analyzer, reviewer, planner, critic) that run a model. With
``VIRTUOSO_AGENT_BOX=off`` it is the plain runner it wraps. With
``required`` each command gets its own box:

* ``workspace="cwd"`` binds the command's working directory (writable only
  with ``writable``); ``workspace=None`` binds none (an advisory CLI gets its
  input in its prompt and works in its home);
* the environment is the agent environment policy's (``env -i`` plus the
  allowlist), the CLI's own credentials for a model CLI, and the caller's
  explicit variables; never the daemon's;
* a model CLI with a home profile (claude, codex, agy) gets a run home
  holding only its login (virtuoso/agent_home.py);
* a box that cannot be built gives ``agent_box_unavailable`` and nothing
  runs, never an unboxed run instead.
"""

import os
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence, Union

from virtuoso.agent_box import AgentBoxPolicy, AgentBoxUnavailable, box_environment
from virtuoso.agent_home import AgentHomeError, RunHome, home_profile
from virtuoso.agent_network import box_launcher
from virtuoso.agents.environment import AgentEnvironmentError, AgentEnvironmentPolicy
from virtuoso.core.models import ExecutionResult
from virtuoso.process import ProcessRunner

AGENT_BOX_UNAVAILABLE = "agent_box_unavailable"
# A model CLI's executable name -> (home profile, credential kind).
MODEL_CLIS = {"claude": ("claude", "claude"), "codex": ("codex", "codex"), "agy": ("agy", None)}


class BoxedProcessRunner(ProcessRunner):
    def __init__(
        self,
        box_policy: AgentBoxPolicy,
        environment_policy: Optional[AgentEnvironmentPolicy] = None,
        *,
        workspace: Optional[str] = "cwd",
        writable: Union[bool, Callable[[Optional[Path]], bool]] = False,
        extra_read_only: Sequence[Path] = (),
        base: Optional[ProcessRunner] = None,
    ) -> None:
        if workspace not in ("cwd", None):
            raise ValueError("workspace must be 'cwd' or None")
        self.box_policy = box_policy
        self.environment_policy = environment_policy or AgentEnvironmentPolicy()
        self.workspace = workspace
        self.writable = writable
        self.extra_read_only = tuple(extra_read_only)
        self.base = base or ProcessRunner()

    def run(self, argv: Sequence[str], *, actor: str, cwd: Optional[Path] = None,
            environment: Optional[Mapping[str, str]] = None,
            inherit_environment: bool = True, **kwargs) -> ExecutionResult:
        if not self.box_policy.required:
            return self.base.run(argv, actor=actor, cwd=cwd, environment=environment,
                                 inherit_environment=inherit_environment, **kwargs)
        name = os.path.basename(str(argv[0])) if argv else ""
        profile_name, kind = MODEL_CLIS.get(name, (None, None))
        try:
            built = self.environment_policy.build_for_agent(kind, include_credentials=kind is not None)
        except AgentEnvironmentError as error:
            return self._refused(actor, f"agent environment invalid: {error}")
        if built is None:
            return self._refused(actor, "the agent box needs the allowlist environment")
        workspace = Path(cwd) if self.workspace == "cwd" and cwd is not None else None
        run_home = None
        try:
            profile = home_profile(profile_name)
            root = self.environment_policy.run_homes_root
            if profile is not None and root is not None:
                run_home = RunHome.open(Path(root), profile, built, workspace)
                built.update(run_home.environment_overrides())
            spec = self.box_policy.box_for(
                str(argv[0]) if argv else None, workspace,
                read_only=not (self.writable(workspace) if callable(self.writable) else self.writable),
                home=run_home.path if run_home is not None else None,
                extra_read_only=self.extra_read_only,
            )
            if spec is None:  # not required after all (policy swapped)
                return self.base.run(argv, actor=actor, cwd=cwd, environment=environment,
                                     inherit_environment=inherit_environment, **kwargs)
            merged = {**built, **dict(environment or {})}
            if run_home is not None:
                merged.update(run_home.environment_overrides())
            return self.base.run(
                argv, actor=actor, cwd=cwd, environment=box_environment(spec, merged),
                inherit_environment=False, launcher=box_launcher(spec), **kwargs,
            )
        except (AgentBoxUnavailable, AgentHomeError) as error:
            return self._refused(actor, str(error))
        finally:
            if run_home is not None:
                run_home.finish()

    @staticmethod
    def _refused(actor: str, reason: str) -> ExecutionResult:
        return ExecutionResult(
            success=False, agent=actor, exit_code=None,
            stderr=f"Agent box unavailable: {reason}", error_type=AGENT_BOX_UNAVAILABLE,
        )


__all__ = ["AGENT_BOX_UNAVAILABLE", "BoxedProcessRunner"]
