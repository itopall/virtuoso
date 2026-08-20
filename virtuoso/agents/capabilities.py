"""Typed, vendor-neutral capabilities used only for agent task routing."""

from enum import Enum
from typing import Iterable, Tuple


class AgentTaskCapability(str, Enum):
    CODE_GENERATE = "code.generate"
    CODE_MODIFY = "code.modify"
    CODE_REFACTOR = "code.refactor"
    CODE_DEBUG = "code.debug"
    TEST_WRITE = "test.write"
    TEST_FIX = "test.fix"
    ARCHITECTURE_ANALYZE = "architecture.analyze"
    DOCUMENTATION_WRITE = "documentation.write"
    REVIEW_SUGGEST = "review.suggest"
    RESEARCH_PERFORM = "research.perform"
    SHELL_EXECUTE = "shell.execute"


DEFAULT_TASK_CAPABILITIES = (AgentTaskCapability.CODE_MODIFY,)

MUTATION_REQUIRED_CAPABILITIES = frozenset(
    {
        AgentTaskCapability.CODE_GENERATE,
        AgentTaskCapability.CODE_MODIFY,
        AgentTaskCapability.CODE_REFACTOR,
        AgentTaskCapability.CODE_DEBUG,
        AgentTaskCapability.TEST_WRITE,
        AgentTaskCapability.TEST_FIX,
        AgentTaskCapability.DOCUMENTATION_WRITE,
    }
)


def requires_workspace_mutation(values: Iterable[str | AgentTaskCapability]) -> bool:
    return bool(
        set(
            parse_agent_capabilities(
                values,
                field_name="completion_required_capabilities",
                allow_empty=True,
            )
        )
        & MUTATION_REQUIRED_CAPABILITIES
    )


def parse_agent_capabilities(
    values: Iterable[str | AgentTaskCapability],
    *,
    field_name: str = "capabilities",
    allow_empty: bool = False,
) -> Tuple[AgentTaskCapability, ...]:
    parsed = []
    seen = set()
    for raw in values:
        try:
            capability = raw if isinstance(raw, AgentTaskCapability) else AgentTaskCapability(raw)
        except ValueError as error:
            raise ValueError(f"Unknown agent capability in {field_name}: {raw}") from error
        if capability in seen:
            raise ValueError(f"Duplicate agent capability in {field_name}: {capability.value}")
        seen.add(capability)
        parsed.append(capability)
    if not parsed and not allow_empty:
        raise ValueError(f"{field_name} must not be empty")
    return tuple(parsed)
