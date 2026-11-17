"""Deterministic plan comparison and dependency-aware accepted-work reuse."""

import hashlib
import json
import uuid
from dataclasses import replace

from virtuoso.core.models import ReviewStatus, TaskStatus, WorkspaceStatus
from virtuoso.core.planning import (
    PlanAgentRequestChange,
    PlanCapabilityChange,
    PlanComparison,
    PlanEdge,
    PlanImpact,
    PlanNode,
    PlanNodeAction,
    PlanNodeActionType,
    PlanNodeChange,
    utc_now,
)
from virtuoso.storage.review_store import ReviewStore
from virtuoso.storage.task_store import TaskStore
from virtuoso.storage.validation_store import ValidationStore
from virtuoso.storage.workspace_store import WorkspaceStore


AUTHORITATIVE_FIELDS = (
    "title",
    "description",
    "required_capabilities",
    "preferred_capabilities",
    "requested_agent",
    "review_required",
    "publish_required",
)


def version_fingerprint(version) -> str:
    raw = json.dumps(version.to_dict(), sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def lineage(node: PlanNode) -> str:
    return node.lineage_node_id or node.node_id


def align_proposal_to_source(proposal, source_version):
    """Preserve identity only for exact stable node keys; no semantic/LLM matching."""
    source_by_key = {node.node_key: node for node in source_version.nodes}
    id_map = {}
    nodes = []
    for node in proposal.nodes:
        source = source_by_key.get(node.node_key)
        if source is None:
            selected = replace(node, lineage_node_id=node.lineage_node_id or node.node_id)
        else:
            selected = replace(
                node,
                node_id=source.node_id,
                lineage_node_id=lineage(source),
            )
        id_map[node.node_id] = selected.node_id
        nodes.append(selected)
    edges = tuple(
        PlanEdge(id_map[edge.from_node], id_map[edge.to_node], edge.edge_type)
        for edge in proposal.edges
    )
    return replace(proposal, nodes=tuple(nodes), edges=edges)


def authoritative_node(node: PlanNode) -> dict:
    return {
        "title": node.title,
        "description": node.description,
        "required_capabilities": tuple(sorted(item.value for item in node.required_capabilities)),
        "preferred_capabilities": tuple(sorted(item.value for item in node.preferred_capabilities)),
        "requested_agent": node.requested_agent,
        "review_required": bool(node.review_required),
        "publish_required": bool(node.publish_required),
    }


def compare_plans(source_version, proposal, accepted_lineages=()) -> PlanComparison:
    accepted = set(accepted_lineages)
    old = {lineage(node): node for node in source_version.nodes}
    new = {lineage(node): node for node in proposal.nodes}
    added = []
    removed = []
    modified = []
    unchanged = []
    capability_changes = []
    agent_changes = []
    accepted_changes = set()
    for key in sorted(old.keys() | new.keys()):
        before, after = old.get(key), new.get(key)
        if before is None:
            added.append(PlanNodeChange(key, after.node_key))  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
            continue
        if after is None:
            protected = key in accepted
            removed.append(PlanNodeChange(key, before.node_key, (), protected))
            if protected: accepted_changes.add(key)
            continue
        before_fields, after_fields = authoritative_node(before), authoritative_node(after)
        changed = tuple(name for name in AUTHORITATIVE_FIELDS if before_fields[name] != after_fields[name])
        protected = bool(changed and key in accepted)
        record = PlanNodeChange(key, after.node_key, changed, protected)
        (modified if changed else unchanged).append(record)
        if protected: accepted_changes.add(key)
        required_before = set(before_fields["required_capabilities"])
        required_after = set(after_fields["required_capabilities"])
        preferred_before = set(before_fields["preferred_capabilities"])
        preferred_after = set(after_fields["preferred_capabilities"])
        if required_before != required_after or preferred_before != preferred_after:
            capability_changes.append(PlanCapabilityChange(
                key,
                tuple(sorted(required_after - required_before)),
                tuple(sorted(required_before - required_after)),
                tuple(sorted(preferred_after - preferred_before)),
                tuple(sorted(preferred_before - preferred_after)),
            ))
        if before.requested_agent != after.requested_agent:
            agent_changes.append(PlanAgentRequestChange(key, before.requested_agent, after.requested_agent))
    old_node_lineage = {node.node_id: lineage(node) for node in source_version.nodes}
    new_node_lineage = {node.node_id: lineage(node) for node in proposal.nodes}
    old_edges = {(old_node_lineage[e.from_node], old_node_lineage[e.to_node]) for e in source_version.edges}
    new_edges = {(new_node_lineage[e.from_node], new_node_lineage[e.to_node]) for e in proposal.edges}
    added_edges = tuple(PlanEdge(*item) for item in sorted(new_edges - old_edges))
    removed_edges = tuple(PlanEdge(*item) for item in sorted(old_edges - new_edges))
    if any(a in accepted or b in accepted for a, b in (new_edges ^ old_edges)):
        accepted_changes.update({item for edge in (new_edges ^ old_edges) for item in edge if item in accepted})
    impact = _impact(added, removed, modified, added_edges, removed_edges, accepted_changes)
    return PlanComparison(
        1, f"comparison_{uuid.uuid4().hex}", source_version.goal_id,
        source_version.version_id, proposal.plan_id,
        tuple(added), tuple(removed), tuple(modified), tuple(unchanged),
        added_edges, removed_edges, tuple(capability_changes), tuple(agent_changes),
        utc_now(), impact, tuple(sorted(accepted_changes)),
    )


def _impact(added, removed, modified, added_edges, removed_edges, accepted_changes):
    if accepted_changes:
        return PlanImpact.HIGH
    if not any((added, removed, modified, added_edges, removed_edges)):
        return PlanImpact.NONE
    if added or removed or added_edges or removed_edges:
        return PlanImpact.MEDIUM
    if all(item.changed_fields == ("description",) for item in modified):
        return PlanImpact.LOW
    return PlanImpact.MEDIUM


def accepted_lineages(project, store, version):
    links, issues = store.links(version.goal_id, version.version_id)
    if issues:
        return ()
    mapping = {item.node_id: item.task_id for item in links}
    result = []
    for node in version.nodes:
        task_id = mapping.get(node.node_id)
        if task_id and accepted_snapshot(project, task_id) is not None:
            result.append(lineage(node))
    return tuple(sorted(result))


def build_node_actions(project, store, source_version, target_nodes, target_edges):
    old = {lineage(node): node for node in source_version.nodes}
    new = {lineage(node): node for node in target_nodes}
    source_incoming = _incoming(source_version.nodes, source_version.edges)
    target_incoming = _incoming(target_nodes, target_edges)
    links, issues = store.links(source_version.goal_id, source_version.version_id)
    if issues:
        raise ValueError("source_plan_linkage_corrupt")
    source_links = {item.node_id: item for item in links}
    target_order = _topological(target_nodes, target_edges)
    actions = {}
    for target_id in target_order:
        node = next(item for item in target_nodes if item.node_id == target_id)
        key = lineage(node)
        source = old.get(key)
        if source is None:
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.NEW, "new_lineage")
            continue
        if authoritative_node(source) != authoritative_node(node):
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.RERUN, "authoritative_definition_changed")
            continue
        source_dependencies = {lineage(_node(source_version.nodes, item)) for item in source_incoming[source.node_id]}
        target_dependencies = {lineage(_node(target_nodes, item)) for item in target_incoming[node.node_id]}
        if source_dependencies != target_dependencies:
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.RERUN, "dependency_lineage_changed")
            continue
        link = source_links.get(source.node_id)
        snapshot = accepted_snapshot(project, link.task_id) if link else None
        if snapshot is None:
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.RERUN, "accepted_snapshot_unavailable")
            continue
        unsafe_dependency = next(
            (dep for dep in sorted(target_dependencies)
             if dep not in actions or actions[dep].action != PlanNodeActionType.REUSE),
            None,
        )
        if unsafe_dependency:
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.RERUN, "dependency_snapshot_not_reused")
            continue
        dependency_identities = tuple(
            f"{dep}:{actions[dep].accepted_snapshot['snapshot_commit']}"
            for dep in sorted(target_dependencies)
        )
        snapshot = dict(snapshot)
        snapshot["dependency_snapshot_identities"] = list(dependency_identities)  # pyright: ignore[reportArgumentType]  # baseline: see quality report
        actions[key] = PlanNodeAction(
            key, node.node_id, PlanNodeActionType.REUSE, "accepted_snapshot_dependency_compatible",
            source_version.version_id, link.task_id, snapshot,  # pyright: ignore[reportOptionalMemberAccess]  # baseline: see quality report
        )
    for key, node in sorted(old.items()):
        if key not in new:
            actions[key] = PlanNodeAction(key, node.node_id, PlanNodeActionType.REMOVED, "lineage_absent_from_target")
    return tuple(actions[key] for key in sorted(actions))


def accepted_snapshot(project, task_id):
    try:
        task = TaskStore(project).get_task(task_id).state
        reviews, issues = ReviewStore(project).scan(task_id)
    except (OSError, ValueError, TypeError):
        return None
    if task.status != TaskStatus.SUCCEEDED:
        return None
    if issues:
        return None
    ordered = sorted(reviews, key=lambda item: (item.completed_at or item.created_at, item.review_id))
    accepted_indexes = [index for index, item in enumerate(ordered) if item.status == ReviewStatus.ACCEPTED]
    if not accepted_indexes:
        return None
    index = accepted_indexes[-1]
    if any(item.status in {ReviewStatus.REWORK_REQUESTED, ReviewStatus.REJECTED} for item in ordered[index + 1:]):
        return None
    review = ordered[index]
    if not review.snapshot_commit or not review.workspace_id:
        return None
    if not review.validation_id:
        return None
    try:
        workspace = WorkspaceStore(project).get(task_id, review.workspace_id)
        validation = ValidationStore(project).get(task_id, review.validation_id)
    except (OSError, ValueError, TypeError):
        return None
    if (
        workspace.status != WorkspaceStatus.COMPLETED
        or workspace.attempt != task.attempt
        or review.workspace_generation != workspace.attempt
        or workspace.review_id != review.review_id
        or workspace.validation_id != review.validation_id
        or validation.workspace_id != workspace.workspace_id
        or not validation.allows_progression
        or not validation.workspace_fingerprint
        or review.snapshot_fingerprint != validation.workspace_fingerprint
        or workspace.snapshot_commit != review.snapshot_commit
        or not workspace.base_revision
    ):
        return None
    return {
        "review_id": review.review_id,
        "workspace_id": review.workspace_id,
        "snapshot_commit": review.snapshot_commit,
        "base_revision": workspace.base_revision,
    }


def _incoming(nodes, edges):
    output = {node.node_id: [] for node in nodes}
    for edge in edges: output[edge.to_node].append(edge.from_node)
    return output


def _node(nodes, node_id):
    return next(item for item in nodes if item.node_id == node_id)


def _topological(nodes, edges):
    indegree = {node.node_id: 0 for node in nodes}; adjacency = {node.node_id: [] for node in nodes}
    for edge in edges: indegree[edge.to_node] += 1; adjacency[edge.from_node].append(edge.to_node)
    ready = sorted(key for key, value in indegree.items() if value == 0); result = []
    while ready:
        current = ready.pop(0); result.append(current)
        for target in sorted(adjacency[current]):
            indegree[target] -= 1
            if indegree[target] == 0: ready.append(target); ready.sort()
    return result
