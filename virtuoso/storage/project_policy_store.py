"""Immutable project policy definitions, activations, and current pointer."""

import json
from pathlib import Path

from virtuoso.core.project_policy import PolicyActivation, ProjectPolicy, PolicyValidationError
from virtuoso.storage.filesystem import atomic_create_json, atomic_write_json
from virtuoso.storage.locking import FileLock


class ProjectPolicyStore:
    def __init__(self, project):
        self.project = project
        self.root = project.ai_dir / "policy"
        self.versions_dir = self.root / "versions"
        self.activations_dir = self.root / "activations"
        self.current_path = self.root / "current.json"

    def create_policy(self, record: ProjectPolicy) -> ProjectPolicy:
        path = self.versions_dir / f"{record.policy_id}.json"
        if not atomic_create_json(path, record.to_dict()):
            existing = self.get_policy(record.policy_id)
            if existing != record:
                raise PolicyValidationError("policy_id_collision")
        return record

    def get_policy(self, policy_id: str) -> ProjectPolicy:
        return ProjectPolicy.from_dict(json.loads((self.versions_dir / f"{policy_id}.json").read_text(encoding="utf-8")))

    def policies(self):
        records, issues = [], []
        if not self.versions_dir.is_dir():
            return records, issues
        for path in sorted(self.versions_dir.glob("policy_*.json")):
            try:
                records.append(ProjectPolicy.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except Exception as error:
                issues.append((path, "project_policy", str(error)))
        return sorted(records, key=lambda item: (item.version, item.policy_id)), issues

    def create_activation(self, record: PolicyActivation) -> PolicyActivation:
        path = self.activations_dir / f"{record.activation_id}.json"
        if not atomic_create_json(path, record.to_dict()):
            existing = self.get_activation(record.activation_id)
            if existing != record:
                raise PolicyValidationError("policy_activation_id_collision")
        return record

    def get_activation(self, activation_id: str) -> PolicyActivation:
        return PolicyActivation.from_dict(json.loads((self.activations_dir / f"{activation_id}.json").read_text(encoding="utf-8")))

    def activations(self):
        records, issues = [], []
        if not self.activations_dir.is_dir():
            return records, issues
        for path in sorted(self.activations_dir.glob("activation_*.json")):
            try:
                records.append(PolicyActivation.from_dict(json.loads(path.read_text(encoding="utf-8"))))
            except Exception as error:
                issues.append((path, "policy_activation", str(error)))
        return sorted(records, key=lambda item: (item.activated_at, item.activation_id)), issues

    def current_activation(self):
        if not self.current_path.exists():
            return None
        raw = json.loads(self.current_path.read_text(encoding="utf-8"))
        if set(raw) != {"schema_version", "activation_id", "policy_id", "policy_fingerprint"} or raw.get("schema_version") != 1:
            raise PolicyValidationError("policy_current_pointer_invalid")
        activation = self.get_activation(raw["activation_id"])
        if activation.policy_id != raw["policy_id"] or activation.policy_fingerprint != raw["policy_fingerprint"]:
            raise PolicyValidationError("policy_current_pointer_mismatch")
        return activation

    def set_current(self, activation: PolicyActivation) -> None:
        atomic_write_json(self.current_path, {
            "schema_version": 1,
            "activation_id": activation.activation_id,
            "policy_id": activation.policy_id,
            "policy_fingerprint": activation.policy_fingerprint,
        })

    def lock(self, operation: str):
        return FileLock(
            self.project.ai_dir / "locks" / "project-policy.lock",
            owner=f"project-policy:{operation}",
            timeout_seconds=5,
            stale_after_seconds=300,
        )
