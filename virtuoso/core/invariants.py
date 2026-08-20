"""Code-backed inventory of cross-cutting architectural safety contracts."""

from dataclasses import asdict, dataclass
from typing import Tuple


@dataclass(frozen=True)
class InvariantContract:
    invariant_id: str
    name: str
    description: str
    enforced_at: Tuple[str, ...]
    positive_tests: Tuple[str, ...]
    negative_tests: Tuple[str, ...]
    failure_mode: str

    def to_dict(self) -> dict:
        value = asdict(self)
        for key in ("enforced_at", "positive_tests", "negative_tests"):
            value[key] = list(value[key])
        return value


CRITICAL_INVARIANTS = (
    InvariantContract(
        "INV-001", "no-agent-self-human-review",
        "An implementing agent cannot make the authoritative human review decision.",
        ("AuthorizationService", "CoordinationService.review_task"),
        ("tests/test_advisory_reviewer.py::test_human_decision_is_authoritative_and_links_fresh_evidence",),
        ("tests/test_authorization.py::test_agent_is_denied_operator_decisions_even_if_policy_is_misconfigured",),
        "AuthorizationDenied; review state remains unchanged.",
    ),
    InvariantContract(
        "INV-002", "advisory-is-not-human-authority",
        "Advisory analysis can suggest but cannot decide human review.",
        ("AdvisoryReviewService", "ReviewStore"),
        ("tests/test_advisory_reviewer.py::test_looks_good_is_advisory_even_at_full_confidence",),
        ("tests/test_advisory_reviewer.py::test_needs_changes_and_high_risk_never_mutate_human_review",),
        "Suggestion is durable; human review remains pending.",
    ),
    InvariantContract(
        "INV-003", "agent-cannot-publish",
        "Agents cannot authorize or execute local publish.",
        ("AuthorizationService", "PublishService", "PlanPublishService"),
        ("tests/test_publish.py::test_role_separation_smoke_reviewer_accepts_publisher_merges",),
        ("tests/test_plan_publish.py::test_agent_denied_and_plan_completion_never_auto_publishes",),
        "AuthorizationDenied; canonical target is unchanged.",
    ),
    InvariantContract(
        "INV-004", "agent-cannot-remote-push",
        "Remote delivery push requires an authorized human operator.",
        ("AuthorizationService", "RemoteDeliveryService"),
        ("tests/test_remote_delivery.py::test_push_is_exact_explicit_idempotent_and_journaled",),
        ("tests/test_remote_delivery.py::test_agent_push_is_hard_denied_even_if_granted",),
        "Authorization or human-boundary denial before provider invocation.",
    ),
    InvariantContract(
        "INV-005", "no-remote-merge",
        "Virtuoso creates proposals but never merges a remote pull request.",
        ("RemoteDeliveryService", "PullRequestProvider contract", "HardSafetyInvariants"),
        ("tests/test_remote_delivery.py::test_pr_proposal_creation_idempotence_and_merged_observation",),
        ("tests/test_remote_delivery.py::test_web_page_escapes_remote_fields_and_has_confirmation_only_actions",),
        "No merge entry point or provider command exists.",
    ),
    InvariantContract(
        "INV-006", "no-force-push",
        "Remote transport never uses force semantics or direct target refspecs.",
        ("GitRemoteDeliveryProvider", "HardSafetyInvariants"),
        ("tests/test_remote_delivery.py::test_task_remote_delivery_smoke_real_bare_repository",),
        ("tests/test_remote_delivery.py::test_git_provider_has_no_force_or_target_push_path",),
        "Unsafe ref/command rejected; no remote mutation.",
    ),
    InvariantContract(
        "INV-007", "no-automatic-plan-approval",
        "Planner output remains a proposal until a human-authorized decision.",
        ("PlanService", "AuthorizationService", "HardSafetyInvariants"),
        ("tests/test_plan_evolution.py::test_controlled_replan_smoke_completes_without_auto_publish",),
        ("tests/test_plan_evolution.py::test_confidence_one_remains_proposal_and_agent_cannot_request_or_activate",),
        "Plan stays proposed and releases no task.",
    ),
    InvariantContract(
        "INV-008", "no-automatic-artifact-trust",
        "Artifact output is untrusted until explicit authorized acceptance.",
        ("ArtifactService", "AuthorizationService", "HardSafetyInvariants"),
        ("tests/test_controlled_delegation.py::test_accepted_parent_and_review_decisions_remain_independent",),
        ("tests/test_controlled_delegation.py::test_proposal_is_strict_advisory_and_requires_human",),
        "Artifact cannot become accepted or handoff input.",
    ),
    InvariantContract(
        "INV-009", "no-recursive-autonomous-delegation",
        "Delegation is proposed, depth-bounded, and human approved.",
        ("DelegationService", "DelegationLimits", "ProjectPolicyService"),
        ("tests/test_controlled_delegation.py::test_modify_approval_materializes_once_and_routes_specialist",),
        ("tests/test_controlled_delegation.py::test_depth_budget_and_recursion_are_inert",),
        "Proposal is rejected or remains inert; no support task is materialized.",
    ),
    InvariantContract(
        "INV-010", "running-context-immutable",
        "A running attempt uses its frozen execution and policy manifest.",
        ("DurableRunTracker", "ExecutionContextManifest", "TaskStore"),
        ("tests/test_project_policy.py::test_attempt_policy_freeze_plan_binding_and_policy_change_smoke",),
        ("tests/test_requirements.py::test_amend_before_claim_is_audited_and_after_claim_is_rejected",),
        "Mutation is rejected; current attempt retains original fingerprint.",
    ),
    InvariantContract(
        "INV-011", "accepted-snapshots-immutable",
        "Accepted snapshots and published history are append-only evidence.",
        ("ReviewStore", "WorkspaceStore", "PlanStore"),
        ("tests/test_reviews_snapshot.py::test_accept_requires_snapshot_is_idempotent_and_main_is_immutable",),
        ("tests/test_plan_publish_evolution.py::test_published_v1_history_and_merge_provenance_remain_immutable",),
        "New records supersede; accepted evidence is not rewritten.",
    ),
    InvariantContract(
        "INV-012", "policy-never-expands-authority",
        "Project policy can narrow behavior but cannot grant capabilities or relax hard safety.",
        ("ProjectPolicyService", "AuthorizationService", "SystemPolicyBounds"),
        ("tests/test_project_policy.py::test_agent_allowlist_only_narrows_and_never_grants_capability",),
        ("tests/test_project_policy.py::test_safety_relaxation_negative_smoke_unknown_and_hard_data_fail_closed",),
        "Policy validation or authorization denies; effective policy is unchanged.",
    ),
    InvariantContract(
        "INV-013", "authorization-and-policy-intersect",
        "Governance-sensitive actions require authorization and effective project policy.",
        ("AuthorizationService", "ProjectPolicyService", "application services"),
        ("tests/test_project_policy.py::test_policy_and_authorization_and_system_upper_bounds_both_apply",),
        ("tests/test_project_policy.py::test_policy_blockers_artifact_replan_publish_and_replay_are_explicit",),
        "Either denial blocks before authoritative side effect.",
    ),
    InvariantContract(
        "INV-014", "canonical-repository-protected",
        "Execution and review do not mutate the canonical repository before authorized publish.",
        ("GitWorktreeManager", "GitPublishManager", "PublishService"),
        ("tests/test_worktree_execution.py::test_same_project_tasks_execute_in_parallel_in_distinct_worktrees",),
        ("tests/test_publish.py::test_dirty_target_blocks_without_changing_user_file",),
        "Operation blocks or remains isolated; canonical working tree is preserved.",
    ),
    InvariantContract(
        "INV-015", "remote-requires-local-publish",
        "Remote delivery binds an exact completed local publish record.",
        ("RemoteDeliveryService._subject", "PublishStore", "PlanStore"),
        ("tests/test_remote_delivery.py::test_plan_publish_source_preserves_integration_provenance",),
        ("tests/test_remote_delivery.py::test_proposal_requires_published_source_and_does_not_push",),
        "Proposal is rejected before provider access.",
    ),
    InvariantContract(
        "INV-016", "replay-never-executes",
        "Replay exports bounded evidence and has no execution/provider side effect.",
        ("ObservabilityService", "ExecutionReplayBundle", "PlanReplayBundle"),
        ("tests/test_observability.py::test_replay_is_exact_bounded_redacted_and_deterministic",),
        ("tests/test_observability.py::test_replay_legacy_missing_usage_and_agent_export_denied",),
        "Read/export denial or evidence-only response.",
    ),
    InvariantContract(
        "INV-017", "observability-never-routes",
        "Observability derives projections and never changes routing state.",
        ("ObservabilityService", "AgentRouter"),
        ("tests/test_observability.py::test_task_timeline_decision_trace_blocker_and_pagination",),
        ("tests/test_advisory_reviewer.py::test_agent_cannot_decide_and_advisory_never_changes_routing",),
        "Projection remains read-only and routing record is unchanged.",
    ),
    InvariantContract(
        "INV-018", "support-task-not-dag-mutation",
        "Delegated support tasks do not become DAG nodes or dependencies.",
        ("DelegationService", "PlanStore"),
        ("tests/test_controlled_delegation.py::test_research_delegation_continuation_smoke",),
        ("tests/test_controlled_delegation.py::test_support_task_is_not_dag_node_and_superseded_plan_blocks_it",),
        "Support task is linked separately; DAG structure is unchanged.",
    ),
    InvariantContract(
        "INV-019", "superseded-plan-releases-no-work",
        "A superseded plan version cannot release new nodes or support work.",
        ("DagScheduler", "PlanService", "DelegationService"),
        ("tests/test_plan_evolution.py::test_simple_replan_reuses_accepted_a_removes_b_and_creates_c",),
        ("tests/test_plan_evolution.py::test_superseded_scheduler_and_idempotent_crash_reconciliation",),
        "Scheduler returns no new work and preserves history.",
    ),
)


INVARIANTS_BY_ID = {item.invariant_id: item for item in CRITICAL_INVARIANTS}
