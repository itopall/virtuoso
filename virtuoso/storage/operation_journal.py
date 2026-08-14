"""Small intent/commit journal for exact forward-only workflows."""
import json
from dataclasses import asdict,dataclass
from typing import Optional
from .filesystem import atomic_create_json
@dataclass(frozen=True)
class FilesystemOperation:
    schema_version:int;operation_id:str;operation_type:str;subject_id:str;intent:dict;started_at:str;committed_at:Optional[str]=None;status:str="started"
    def to_dict(self):return asdict(self)
class FilesystemOperationJournal:
    TYPES=frozenset({
        "delegation_materialization", "parent_continuation",
        "remote_delivery_push", "remote_pr_create",
        "policy_activation",
    })
    def __init__(self,project):self.project=project;self.root=project.ai_dir/"operations"
    def start(self,v):
        if v.operation_type not in self.TYPES or v.status!="started" or v.committed_at is not None:raise ValueError("Invalid operation intent")
        root=self.root/v.operation_id;root.mkdir(parents=True,exist_ok=True);path=root/"intent.json"
        if not atomic_create_json(path,v.to_dict()):
            old=self.get(v.operation_id)
            if old.intent!=v.intent or old.subject_id!=v.subject_id or old.operation_type!=v.operation_type:raise ValueError("operation_journal_ambiguous")
        return self.get(v.operation_id)
    def commit(self,operation_id,committed_at):
        current=self.get(operation_id);path=self.root/operation_id/"commit.json";payload={"schema_version":1,"operation_id":operation_id,"committed_at":committed_at,"status":"committed"}
        if not atomic_create_json(path,payload):
            old=json.loads(path.read_text(encoding="utf-8"))
            if old.get("schema_version")!=1 or old.get("operation_id")!=operation_id or old.get("status")!="committed" or not old.get("committed_at"):raise ValueError("operation_commit_ambiguous")
            committed_at=old["committed_at"]
        return FilesystemOperation(**{**current.to_dict(),"committed_at":committed_at,"status":"committed"})
    def get(self,i):
        raw=json.loads((self.root/i/"intent.json").read_text(encoding="utf-8"));commit=self.root/i/"commit.json"
        if commit.exists():
            c=json.loads(commit.read_text(encoding="utf-8"));raw.update({"committed_at":c["committed_at"],"status":"committed"})
        return FilesystemOperation(**raw)
    def scan(self):
        out=[];issues=[]
        if not self.root.is_dir():return out,issues
        for p in sorted(self.root.glob("operation_*/")):
            try:out.append(self.get(p.name))
            except Exception as e:issues.append((p,"filesystem_operation",str(e)))
        return out,issues
