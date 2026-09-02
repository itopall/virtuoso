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
        return parse_plan_output(result.stdout,context,planner=self.name,planner_version=self.version,max_nodes=self.definition.max_nodes,max_edges=self.definition.max_edges,max_node_description_chars=self.definition.max_node_description_chars,max_plan_bytes=self.definition.max_plan_bytes)
    def build_prompt(self,context):
        title=self.redactor.redact_text(context.title,max_chars=500)
        description=self.redactor.redact_text(context.description,max_chars=32000)
        conventions=self.redactor.redact_text(context.conventions,max_chars=16000)
        policy=self.redactor.redact_mapping(context.routing_policy,max_chars=8000)
        replan = ""
        if context.replan_context:
            bounded = self.redactor.redact_mapping(context.replan_context, max_chars=32000)
            replan = ("\nThis is an operator-requested re-plan. Preserve provided node_key values for unchanged logical nodes; use new keys for new work. Accepted work is evidence, not authority to rewrite it. "
                      f"Bounded re-plan context: {json.dumps(bounded,sort_keys=True)}")
        return ("Advisory planning only. Do not execute, approve, review, publish, or edit. Return exactly schema-v2 JSON with fields summary, confidence, epics, nodes, edges. "
                "Each epic has epic_key,title,description,display_order,metadata; do not invent epic_id. Each node has node_key,epic_key,title,description,execution_kind,required_capabilities,preferred_capabilities,requested_agent,validation_expectations,priority,metadata. "
                "execution_kind must be task. validation_expectations may contain only the known identifiers below and never commands. priority is an integer from 0 through 100. Each edge has from,to. No hidden reasoning.\n"
                f"Project: {context.project}\nGoal: {title}\nDescription:\n{description}\nRouting policy: {json.dumps(policy,sort_keys=True)}\n"
                f"Objective revision: {context.objective_revision}\nKnown capabilities: {json.dumps(context.known_capabilities)}\nKnown agents: {json.dumps(context.known_agents)}\n"
                f"Known validation expectations: {json.dumps(context.known_validation_expectations)}\nConventions:\n{conventions}{replan}")
