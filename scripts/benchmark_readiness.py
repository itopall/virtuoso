#!/usr/bin/env python3
"""Small local synthetic capacity probe; results are evidence, not an SLA."""

import json
import platform
import sys
import tempfile
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from virtuoso.core.artifacts import ArtifactValidator
from virtuoso.core.observability import TimelineItem, paginate
from virtuoso.core.planning import PlanEdge, PlanNode, validate_dag
from virtuoso.storage.project_store import ProjectStore
from virtuoso.storage.task_store import TaskStore


def measured(operation):
    started = perf_counter()
    value = operation()
    return round((perf_counter() - started) * 1000, 3), value


def run_benchmarks() -> dict:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        project = ProjectStore.from_name(root / "projects", "synthetic")
        tasks = TaskStore(project)

        one_task_ms, _ = measured(
            lambda: tasks.create_task("# Task\n\nSynthetic", agent="fake")
        )

        def create_tasks():
            for number in range(100):
                tasks.create_task(f"# Task\n\nSynthetic {number}", agent="fake")

        hundred_tasks_ms, _ = measured(create_tasks)

        timeline = tuple(
            TimelineItem(
                f"2026-01-01T00:{number // 60:02d}:{number % 60:02d}+00:00",
                "synthetic", "Timeline event", f"subject_{number}", None,
                "recorded", None, f"records/{number}.json",
            )
            for number in range(1000)
        )
        timeline_ms, timeline_page = measured(
            lambda: paginate(timeline, cursor=None, limit=100)
        )

        nodes = tuple(
            PlanNode(
                f"node_{number}", f"N{number:02d}", f"Node {number}",
                "Synthetic bounded plan node", (), (),
            )
            for number in range(20)
        )
        edges = tuple(
            PlanEdge(nodes[number].node_id, nodes[number + 1].node_id)
            for number in range(19)
        )
        dag_ms, _ = measured(lambda: validate_dag(nodes, edges))

        artifacts = {
            "schema_version": 1,
            "artifacts": [
                {
                    "type": "generic_note",
                    "title": f"Artifact {number}",
                    "summary": "Synthetic artifact-heavy validation",
                    "payload": {"body": "x" * 3500, "tags": [f"tag-{item}" for item in range(50)]},
                }
                for number in range(20)
            ],
        }
        artifact_ms, parsed = measured(lambda: ArtifactValidator().parse_manifest(
            artifacts, project="synthetic", task_id="task_synthetic",
            workspace_id="workspace_synthetic", snapshot_commit="a" * 40,
            source_agent="fake", provenance={"benchmark": True},
        ))

        return {
            "schema_version": 1,
            "environment": {
                "python": platform.python_version(),
                "platform": platform.system(),
                "filesystem": "temporary-local",
            },
            "measurements_ms": {
                "create_1_task": one_task_ms,
                "create_100_tasks": hundred_tasks_ms,
                "paginate_1000_timeline_records": timeline_ms,
                "validate_20_node_dag": dag_ms,
                "validate_20_artifact_manifest": artifact_ms,
            },
            "observed_counts": {
                "stored_tasks": len(tasks.scan_tasks()[0]),
                "timeline_page_items": len(timeline_page["items"]),
                "validated_nodes": len(nodes),
                "validated_artifacts": len(parsed),
            },
            "claim": "Local synthetic measurement only; not a throughput SLA.",
        }


if __name__ == "__main__":
    print(json.dumps(run_benchmarks(), indent=2, sort_keys=True))
