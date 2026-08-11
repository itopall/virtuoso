# 0003: Process boundary, config-driven agents, and iterative fallback

All external processes use one argv-based `ProcessRunner` with normalized
results and timeouts. Vendor command construction lives only in adapter modules.
Agent config stores dynamic import paths so adding an adapter module and config
entry does not require a core change.

The orchestrator owns fallback iteration. Adapters never call the orchestrator,
and every attempt is persisted separately. This ensures the successful fallback
agent, rather than the originally requested agent, is recorded as completing the
task.

Commands were selected from local help output: Claude uses `--print`,
Antigravity uses `--print`, and Codex uses `exec`. No live model/API request was
used to verify behavior.
