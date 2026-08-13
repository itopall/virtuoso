"""Closed operational specializations; roles never grant authority."""

from enum import Enum
from typing import Iterable, Tuple


class AgentRole(str, Enum):
    GENERALIST = "generalist"
    ARCHITECT = "architect"
    IMPLEMENTER = "implementer"
    TESTER = "tester"
    RESEARCHER = "researcher"
    REVIEWER = "reviewer"


def parse_agent_roles(values: Iterable[str | AgentRole], *, field_name="roles") -> Tuple[AgentRole, ...]:
    output=[]
    for raw in values:
        try: role=raw if isinstance(raw,AgentRole) else AgentRole(raw)
        except ValueError as error: raise ValueError(f"Unknown agent role in {field_name}: {raw}") from error
        if role in output: raise ValueError(f"Duplicate agent role in {field_name}: {role.value}")
        output.append(role)
    return tuple(output)
