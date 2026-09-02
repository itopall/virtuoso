"""Generic argv-only advisory planner."""
import json, shutil
from virtuoso.core.planning import AdvisoryPlanner, PlannerExecutionError, parse_plan_output
from virtuoso.core.redaction import ConservativeContextRedactor
from virtuoso.process import ProcessRunner

class ConfiguredCliAdvisoryPlanner(AdvisoryPlanner):
    def __init__(self,definition,process_runner=None,redactor=None):
        self.definition=definition; self.name=definition.name; self.version=definition.version
        self.process_runner=process_runner or ProcessRunner(); self.redactor=redactor or ConservativeContextRedactor()
    def plan(self,context):
        executable=shutil.which(self.definition.executable)
        if not executable: raise PlannerExecutionError("planner_unavailable")
        prompt=self.build_prompt(context)
        result=self.process_runner.run([executable,*(prompt if x=="{prompt}" else x for x in self.definition.arguments)], actor=f"planner:{self.name}", timeout_seconds=self.definition.timeout_seconds, max_stdout_bytes=self.definition.max_plan_bytes, max_stderr_bytes=16*1024)
        if not result.success: raise PlannerExecutionError(result.error_type or "planner_nonzero_exit")
        return parse_plan_output(result.stdout,context,planner=self.name,planner_version=self.version,max_nodes=context.max_nodes,max_edges=context.max_edges,max_node_description_chars=self.definition.max_node_description_chars,max_plan_bytes=self.definition.max_plan_bytes)
    def build_prompt(self,context):
        title=self.redactor.redact_text(context.title,max_chars=500)
        description=self.redactor.redact_text(context.description,max_chars=32000)
        source_request=self.redactor.redact_text(context.source_request,max_chars=32000)
        conventions=self.redactor.redact_text(context.conventions,max_chars=16000)
        replan = ""
        if context.replan_context:
            bounded = self.redactor.redact_mapping(context.replan_context, max_chars=32000)
            replan = ("\nThis is an operator-requested re-plan. Preserve provided node_key values for unchanged logical nodes; use new keys for new work. Accepted work is evidence, not authority to rewrite it. "
                      f"Bounded re-plan context: {json.dumps(bounded,sort_keys=True)}")
        bounded_context=context.to_dict()
        bounded_context.update({"title":title,"objective":description,"source_request":source_request,
                                "project_conventions":conventions,"replan_context":None})
        bounded_context.pop("routing_policy",None)
        return (
            "Advisory planning only. Return JSON only, with no markdown or hidden reasoning. Do not execute, approve, activate, schedule, review, snapshot, preflight, publish, deploy, or edit. "
            "Return exactly schema-v2 JSON with fields schema_version,summary,confidence,epics,nodes,edges. "
            "Each epic has exactly epic_key,title,description,display_order,metadata; never emit epic_id. "
            "Each node has exactly node_key,epic_key,title,description,execution_kind,required_capabilities,preferred_capabilities,requested_agent,validation_expectations,priority,metadata; never emit node_id. "
            "execution_kind must be task. Each edge has exactly from,to and represents a completion-only prerequisite; never emit edge IDs. "
            f"Create no more than the maximum {context.max_nodes} tasks and {context.max_edges} edges. Create small independently reviewable tasks, do not combine unrelated work into giant tasks, and ensure every task belongs to exactly one epic. "
            "Dependencies must represent actual prerequisite relationships. Avoid unnecessary sequential dependencies. No cycles are allowed. "
            "Use only listed capabilities and validation expectation identifiers; never invent capabilities, validation profiles, commands, or shell instructions. Use requested_agent=auto by default. "
            "There is no autonomous publishing. Do not add deployment tasks unless the objective explicitly requests deployment planning and planning_policy_constraints permits it. "
            "Human approval occurs after planning, explicit activation remains separate, and task-level human review remains mandatory.\n"
            f"Deterministic bounded planner context: {json.dumps(bounded_context,sort_keys=True,separators=(',',':'),ensure_ascii=False)}{replan}"
        )
