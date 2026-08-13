"""Append-only artifact, handoff, validation, decision, and context records."""

import json
from dataclasses import dataclass
from pathlib import Path

from virtuoso.core.artifacts import ArtifactDecision, ArtifactHandoff, ArtifactValidation, ExecutionContextManifest, SAFE_ID, TaskArtifact
from .filesystem import atomic_create_json, atomic_write_text
from .project_store import ProjectBoundaryError, ProjectStore


@dataclass(frozen=True)
class ArtifactStoreIssue:
    project:str; path:Path; record_type:str; error:str


class ArtifactStore:
    def __init__(self,project:ProjectStore): self.project=project
    def create_artifact(self,value): self._create(self._artifact_path(value.source_task_id,value.artifact_id),value.to_dict(),value.artifact_id); return value
    def get_artifact(self,task_id,artifact_id): return self._get(self._artifact_path(task_id,artifact_id),TaskArtifact.from_dict,artifact_id,"artifact_id")
    def artifacts(self,task_id): return self._scan(self._task_root(task_id)/"artifacts","artifact_*.json",TaskArtifact.from_dict,"task_artifact")
    def create_validation(self,value): self._create(self._validation_path(value.source_task_id,value.validation_id),value.to_dict(),value.validation_id); return value
    def validations(self,task_id): return self._scan(self._task_root(task_id)/"artifact-validations","validation_*.json",ArtifactValidation.from_dict,"artifact_validation")
    def create_decision(self,value): self._create(self._decision_path(value.source_task_id,value.decision_id),value.to_dict(),value.decision_id); return value
    def decisions(self,task_id): return self._scan(self._task_root(task_id)/"artifact-decisions","decision_*.json",ArtifactDecision.from_dict,"artifact_decision")
    def create_handoff(self,value): self._create(self._handoff_path(value.target_task_id,value.handoff_id),value.to_dict(),value.handoff_id); return value
    def get_handoff(self,target_task_id,handoff_id): return self._get(self._handoff_path(target_task_id,handoff_id),ArtifactHandoff.from_dict,handoff_id,"handoff_id")
    def handoffs(self,target_task_id): return self._scan(self._task_root(target_task_id)/"artifact-handoffs","handoff_*.json",ArtifactHandoff.from_dict,"artifact_handoff")
    def create_context(self,value,rendered):
        path=self._context_path(value.task_id,value.context_id); existing=None
        if path.exists():
            existing=self._get(path,ExecutionContextManifest.from_dict,value.context_id,"context_id")
            if (existing.task_id,existing.attempt,existing.agent,existing.content_fingerprint)!=(value.task_id,value.attempt,value.agent,value.content_fingerprint): raise ValueError("execution_context_collision")
            self._reconcile_context_text(path, value.attempt, rendered)
            return existing
        self._create(path,value.to_dict(),value.context_id)
        self._reconcile_context_text(path, value.attempt, rendered)
        return value
    def get_context(self,task_id,context_id): return self._get(self._context_path(task_id,context_id),ExecutionContextManifest.from_dict,context_id,"context_id")
    def contexts(self,task_id): return self._scan(self._task_root(task_id)/"execution-context","context_*.json",ExecutionContextManifest.from_dict,"execution_context")
    def scan_all_issues(self):
        issues=[]
        if not self.project.tasks_dir.is_dir(): return issues
        for root in sorted(self.project.tasks_dir.glob("*/")):
            task_id=root.name
            for scanner in (self.artifacts,self.validations,self.decisions,self.handoffs,self.contexts): issues.extend(scanner(task_id)[1])
        return issues
    def _artifact_path(self,task_id,artifact_id): return self._path(task_id,"artifacts",artifact_id)
    def _validation_path(self,task_id,value_id): return self._path(task_id,"artifact-validations",value_id)
    def _decision_path(self,task_id,value_id): return self._path(task_id,"artifact-decisions",value_id)
    def _handoff_path(self,task_id,value_id): return self._path(task_id,"artifact-handoffs",value_id)
    def _context_path(self,task_id,value_id): return self._path(task_id,"execution-context",value_id)
    def _path(self,task_id,folder,value_id):
        self._validate(task_id); self._validate(value_id); root=(self._task_root(task_id)/folder).resolve(); path=(root/f"{value_id}.json").resolve()
        try:path.relative_to(root)
        except ValueError as error: raise ProjectBoundaryError("Artifact path escapes task") from error
        return path
    def _task_root(self,task_id): self._validate(task_id); return (self.project.tasks_dir/task_id).resolve()
    @staticmethod
    def _validate(value):
        if not SAFE_ID.fullmatch(value): raise ProjectBoundaryError("Invalid artifact identity")
    @staticmethod
    def _create(path,payload,value_id):
        path.parent.mkdir(parents=True,exist_ok=True)
        if not atomic_create_json(path,payload): raise FileExistsError(value_id)
        return payload
    @staticmethod
    def _get(path,parser,expected,field):
        with path.open(encoding="utf-8") as handle:value=json.load(handle)
        if not isinstance(value,dict): raise ValueError("Artifact record must be object")
        record=parser(value)
        if getattr(record,field)!=expected: raise ValueError("Artifact record identity mismatch")
        return record
    def _scan(self,root,pattern,parser,kind):
        values=[];issues=[]
        if not root.is_dir():return values,issues
        for path in sorted(root.glob(pattern)):
            try:values.append(parser(json.loads(path.read_text(encoding="utf-8"))))
            except (OSError,ValueError,TypeError,json.JSONDecodeError) as error:issues.append(ArtifactStoreIssue(self.project.project_name,path,kind,str(error) or error.__class__.__name__))
        return values,issues

    @staticmethod
    def _reconcile_context_text(path, attempt, rendered):
        """Repair the bounded JSON-before-render crash window exactly."""
        rendered_path = path.with_suffix(".md")
        attempt_path = path.parent / f"attempt_{attempt:03d}.md"
        for target in (rendered_path, attempt_path):
            if target.exists():
                if target.read_text(encoding="utf-8") != rendered:
                    raise ValueError("execution_context_render_collision")
                continue
            atomic_write_text(target, rendered)
