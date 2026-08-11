# 0002: Filesystem stores, local events, and JSON script manifests

Project and task persistence are separated from orchestration so gateways and
agents no longer need to construct coordination paths. New tasks use a unique
directory with `task.md` and atomically replaced `state.json`; legacy flat task
Markdown remains discoverable.

Hooks use a synchronous in-process dispatcher. Script plugins are discovered
from JSON manifests and run as argv without `shell=True`. This avoids a broker,
YAML dependency, and hard-coded plugin names while retaining explicit timeout
and failure policy behavior.
