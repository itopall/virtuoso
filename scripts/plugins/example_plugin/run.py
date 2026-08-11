#!/usr/bin/env python3
"""Non-destructive example hook: print one task completion message."""

import json
import os


def main() -> None:
    event = json.loads(os.environ.get("VIRTUOSO_EVENT_JSON", "{}"))
    project = event.get("project", "unknown-project")
    task_id = event.get("task_id", "unknown-task")
    agent = event.get("agent", "unknown-agent")
    print(f"Virtuoso: {project}/{task_id} completed by {agent}")


if __name__ == "__main__":
    main()
