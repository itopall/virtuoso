"""Typed, bounded collaboration artifacts and immutable execution context."""

import hashlib
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional, Tuple


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ArtifactType(str, Enum):
    ARCHITECTURE_DECISION = "architecture_decision"
    RESEARCH_SUMMARY = "research_summary"
    IMPLEMENTATION_NOTES = "implementation_notes"
    TEST_STRATEGY = "test_strategy"
    INTERFACE_CONTRACT = "interface_contract"
    REVIEW_NOTES = "review_notes"
    GENERIC_NOTE = "generic_note"


class ArtifactStatus(str, Enum):
    DRAFT = "draft"


class ArtifactDecisionType(str, Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class ArtifactHandoffStatus(str, Enum):
    ACTIVE = "active"
    STALE = "stale"


@dataclass(frozen=True)
class ArtifactLimits:
    max_artifact_bytes: int = 64 * 1024
    max_summary_chars: int = 2000
    max_list_items: int = 50
    max_item_chars: int = 4000
    max_artifacts_per_task: int = 20
    max_handoff_context_bytes: int = 128 * 1024

    def __post_init__(self):
        if min(asdict(self).values()) <= 0:
            raise ValueError("Artifact limits must be positive")


@dataclass(frozen=True)
class TaskArtifact:
    artifact_id: str
    artifact_type: ArtifactType
    schema_version: int
    project: str
    source_task_id: str
    source_workspace_id: Optional[str]
    source_snapshot_commit: Optional[str]
    source_agent: str
    title: str
    summary: str
    payload: dict
    created_at: str
    content_fingerprint: str
    provenance: dict
    status: ArtifactStatus
    event_id: str

    def to_dict(self):
        value=asdict(self); value["artifact_type"]=self.artifact_type.value; value["status"]=self.status.value; return value

    @classmethod
    def from_dict(cls,value):
        value=dict(value); value["artifact_type"]=ArtifactType(value["artifact_type"]); value["status"]=ArtifactStatus(value["status"]); return cls(**value)


@dataclass(frozen=True)
class ArtifactValidation:
    schema_version: int
    validation_id: str
    artifact_id: str
    source_task_id: str
    valid: bool
    reason: str
    validated_at: str
    content_fingerprint: str
    finalized_source_snapshot_commit: Optional[str]
    event_id: str

    def to_dict(self): return asdict(self)

    @classmethod
    def from_dict(cls,value): return cls(**value)


@dataclass(frozen=True)
class ArtifactDecision:
    schema_version: int
    decision_id: str
    artifact_id: str
    source_task_id: str
    decision: ArtifactDecisionType
    principal: str
    reason: str
    created_at: str
    event_id: str

    def to_dict(self):
        value=asdict(self); value["decision"]=self.decision.value; return value

    @classmethod
    def from_dict(cls,value):
        value=dict(value); value["decision"]=ArtifactDecisionType(value["decision"]); return cls(**value)


@dataclass(frozen=True)
class ArtifactHandoff:
    schema_version: int
    handoff_id: str
    artifact_id: str
    source_task_id: str
    target_task_id: str
    project: str
    target_plan_version: Optional[str]
    target_node_id: Optional[str]
    created_by: str
    created_at: str
    status: ArtifactHandoffStatus
    artifact_fingerprint: str
    event_id: str

    def to_dict(self):
        value=asdict(self); value["status"]=self.status.value; return value

    @classmethod
    def from_dict(cls,value):
        value=dict(value); value["status"]=ArtifactHandoffStatus(value["status"]); return cls(**value)


@dataclass(frozen=True)
class ExecutionContextManifest:
    schema_version: int
    context_id: str
    task_id: str
    project: str
    attempt: int
    run_id: str
    agent: str
    task_source_fingerprint: str
    requirement_resolution_id: Optional[str]
    routing_decision_id: Optional[str]
    dependency_snapshots: Tuple[str, ...]
    artifact_handoffs: Tuple[dict, ...]
    project_context_version: str
    created_at: str
    content_fingerprint: str
    policy_id: Optional[str] = None
    policy_version: Optional[int] = None
    policy_fingerprint: Optional[str] = None

    def to_dict(self):
        value=asdict(self); value["dependency_snapshots"]=list(self.dependency_snapshots); value["artifact_handoffs"]=[dict(item) for item in self.artifact_handoffs]; return value

    @classmethod
    def from_dict(cls,value):
        value=dict(value); value["dependency_snapshots"]=tuple(value.get("dependency_snapshots",())); value["artifact_handoffs"]=tuple(dict(item) for item in value.get("artifact_handoffs",())); value.setdefault("policy_id",None); value.setdefault("policy_version",None); value.setdefault("policy_fingerprint",None); return cls(**value)


@dataclass(frozen=True)
class ExecutionContextDelivery:
    """Bounded immutable context passed to an agent without canonical path access."""

    schema_version: int
    context_id: str
    task_id: str
    attempt: int
    content_fingerprint: str
    delivery_fingerprint: str
    rendered: str

    def to_dict(self):
        return asdict(self)


class ArtifactValidationError(ValueError): pass
class ArtifactTransitionError(ValueError): pass


SCHEMAS = {
    ArtifactType.ARCHITECTURE_DECISION: {
        "problem": str, "decision": str, "constraints": list, "interfaces": list, "risks": list,
    },
    ArtifactType.RESEARCH_SUMMARY: {
        "question": str, "findings": list, "assumptions": list, "open_questions": list,
    },
    ArtifactType.IMPLEMENTATION_NOTES: {"changes": list, "constraints": list, "follow_ups": list},
    ArtifactType.TEST_STRATEGY: {"scope": str, "cases": list, "risks": list},
    ArtifactType.INTERFACE_CONTRACT: {"interface": str, "inputs": list, "outputs": list, "constraints": list},
    ArtifactType.REVIEW_NOTES: {"scope": str, "findings": list, "recommendations": list},
    ArtifactType.GENERIC_NOTE: {"body": str, "tags": list},
}


class ArtifactValidator:
    def __init__(self,limits:ArtifactLimits=ArtifactLimits()): self.limits=limits

    def parse_manifest(self,manifest,*,project,task_id,workspace_id,snapshot_commit,source_agent,provenance):
        if isinstance(manifest,str):
            if len(manifest.encode())>self.limits.max_artifact_bytes*self.limits.max_artifacts_per_task: raise ArtifactValidationError("artifact_manifest_too_large")
            try: manifest=json.loads(manifest)
            except json.JSONDecodeError as error: raise ArtifactValidationError("artifact_manifest_invalid_json") from error
        if not isinstance(manifest,dict) or set(manifest)!={"schema_version","artifacts"} or manifest["schema_version"]!=1 or not isinstance(manifest["artifacts"],list): raise ArtifactValidationError("artifact_manifest_schema_invalid")
        if not 1<=len(manifest["artifacts"])<=self.limits.max_artifacts_per_task: raise ArtifactValidationError("artifact_count_invalid")
        return tuple(self._artifact(raw,project,task_id,workspace_id,snapshot_commit,source_agent,provenance) for raw in manifest["artifacts"])

    def _artifact(self,raw,project,task_id,workspace_id,snapshot_commit,source_agent,provenance):
        if not isinstance(raw,dict) or set(raw)!={"type","title","summary","payload"}: raise ArtifactValidationError("artifact_fields_invalid")
        try: artifact_type=ArtifactType(raw["type"])
        except (TypeError,ValueError) as error: raise ArtifactValidationError("artifact_type_unknown") from error
        title=self._text(raw["title"],300,"artifact_title_invalid"); summary=self._text(raw["summary"],self.limits.max_summary_chars,"artifact_summary_invalid")
        payload=raw["payload"]; contract=SCHEMAS[artifact_type]
        if not isinstance(payload,dict) or set(payload)!=set(contract): raise ArtifactValidationError("artifact_payload_schema_invalid")
        normalized={}
        for name,expected in contract.items():
            value=payload[name]
            if expected is str: normalized[name]=self._text(value,self.limits.max_item_chars,"artifact_payload_text_invalid")
            else:
                if not isinstance(value,list) or len(value)>self.limits.max_list_items: raise ArtifactValidationError("artifact_payload_list_invalid")
                normalized[name]=[self._text(item,self.limits.max_item_chars,"artifact_payload_item_invalid") for item in value]
        content={"type":artifact_type.value,"title":title,"summary":summary,"payload":normalized}
        encoded=json.dumps(content,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
        if len(encoded)>self.limits.max_artifact_bytes: raise ArtifactValidationError("artifact_too_large")
        fingerprint="sha256:"+hashlib.sha256(encoded).hexdigest()
        return TaskArtifact(f"artifact_{uuid.uuid4().hex}",artifact_type,1,project,task_id,workspace_id,snapshot_commit,source_agent,title,summary,normalized,utc_now(),fingerprint,dict(provenance),ArtifactStatus.DRAFT,f"event_{uuid.uuid4().hex}")

    @staticmethod
    def _text(value,limit,error):
        if not isinstance(value,str) or not value.strip() or len(value)>limit: raise ArtifactValidationError(error)
        return value.strip()


def canonical_fingerprint(value:Any)->str:
    raw=json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False).encode()
    return "sha256:"+hashlib.sha256(raw).hexdigest()
