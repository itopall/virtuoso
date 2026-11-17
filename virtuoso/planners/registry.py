"""Strict opt-in planner registry."""
import importlib, json, re
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple
from virtuoso.core.planning import AdvisoryPlanner
from virtuoso.process import construct_with_runner

KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
class PlannerConfigError(ValueError): pass

@dataclass(frozen=True)
class PlannerDefinition:
    name: str; adapter_path: str; enabled: bool; executable: str
    arguments: Tuple[str, ...]; timeout_seconds: float; version: str
    max_nodes: int = 20; max_edges: int = 100
    max_node_description_chars: int = 4000; max_plan_bytes: int = 256 * 1024

class PlannerRegistry:
    def use_process_runner(self, runner) -> None:
        """Run CLI adapters created from now on through ``runner``."""
        self._process_runner = runner

    def __init__(self, definitions=(), *, default_planner=None):
        self.default_planner=default_planner; self._definitions={}; self._instances={}
        for item in definitions:
            self._validate(item)
            if item.name in self._definitions: raise PlannerConfigError(f"Duplicate planner: {item.name}")
            self._definitions[item.name]=item
        if default_planner is not None and (default_planner not in self._definitions or not self._definitions[default_planner].enabled):
            raise PlannerConfigError("Default planner is unknown or disabled")
    @classmethod
    def from_file(cls, path: Path):
        try: payload=json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError,json.JSONDecodeError) as error: raise PlannerConfigError(f"Cannot read planner config: {error}") from error
        if not isinstance(payload,dict) or payload.get("schema_version")!=1 or set(payload)-{"schema_version","default_planner","planners"}:
            raise PlannerConfigError("Planner config schema is invalid")
        raw=payload.get("planners")
        if not isinstance(raw,dict): raise PlannerConfigError("Planner definitions must be an object")
        allowed={"adapter","enabled","executable","arguments","timeout_seconds","version","max_nodes","max_edges","max_node_description_chars","max_plan_bytes"}
        definitions=[]
        for name, value in raw.items():
            if not isinstance(value,dict) or set(value)-allowed: raise PlannerConfigError(f"Invalid planner: {name}")
            arguments=value.get("arguments")
            if not isinstance(arguments,list) or not all(isinstance(x,str) for x in arguments): raise PlannerConfigError("Planner arguments must be strings")
            definitions.append(PlannerDefinition(name, _string(value,"adapter"), value.get("enabled",False),
                _string(value,"executable"), tuple(arguments), float(value.get("timeout_seconds",60)), _string(value,"version"),
                int(value.get("max_nodes",20)), int(value.get("max_edges",100)), int(value.get("max_node_description_chars",4000)), int(value.get("max_plan_bytes",256*1024))))
        return cls(definitions, default_planner=payload.get("default_planner"))
    def keys(self): return tuple(k for k,v in self._definitions.items() if v.enabled)
    def definition(self,name=None):
        key=name or self.default_planner
        if not key or key not in self._definitions or not self._definitions[key].enabled: raise PlannerConfigError("Planner is unavailable")
        return self._definitions[key]
    def get(self,name=None):
        definition=self.definition(name)
        if definition.name not in self._instances:
            try: module, cls_name=definition.adapter_path.split(":",1); adapter=getattr(importlib.import_module(module),cls_name)
            except (ValueError,ImportError,AttributeError) as error: raise PlannerConfigError(f"Cannot load planner adapter: {error}") from error
            if not isinstance(adapter,type) or not issubclass(adapter,AdvisoryPlanner): raise PlannerConfigError("Planner adapter does not implement AdvisoryPlanner")
            self._instances[definition.name]=construct_with_runner(adapter, definition, getattr(self, "_process_runner", None))
        return self._instances[definition.name]
    def register_instance(self,definition,instance): self._validate(definition); self._definitions[definition.name]=definition; self._instances[definition.name]=instance
    @staticmethod
    def _validate(item):
        if not KEY.fullmatch(item.name) or item.arguments.count("{prompt}")!=1: raise PlannerConfigError("Planner identity or prompt placeholder is invalid")
        if not isinstance(item.enabled,bool) or not 0<item.timeout_seconds<=300: raise PlannerConfigError("Planner enabled/timeout is invalid")
        if not 1<=item.max_nodes<=100 or not 0<=item.max_edges<=1000 or not 1<=item.max_node_description_chars<=20000 or not 1024<=item.max_plan_bytes<=2*1024*1024:
            raise PlannerConfigError("Planner limits are invalid")
def _string(value,key):
    selected=value.get(key)
    if not isinstance(selected,str) or not selected: raise PlannerConfigError(f"Planner {key} must be a string")
    return selected
