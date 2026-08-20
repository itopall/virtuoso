# Local synthetic benchmark results

Command: `python3 scripts/benchmark_readiness.py`

Environment observed during the Phase 23 audit: Linux, Python 3.10.12,
temporary local filesystem. One sample run produced:

| Scenario | Duration |
|---|---:|
| Create 1 durable task | 7.134 ms |
| Create 100 durable tasks | 555.860 ms |
| Paginate 1,000 in-memory timeline records (100-item page) | 2.280 ms |
| Validate a 20-node / 19-edge DAG | 0.107 ms |
| Validate a 20-artifact bounded manifest | 2.157 ms |

These are rough local measurements, not throughput, tail-latency or remote
provider SLAs. CI/host/filesystem variance is expected. The script uses actual
task storage, timeline pagination, DAG validation and artifact validation code,
but does not model concurrent agents, Git worktree creation, provider latency or
large repository checkout cost.

## Current recommended pilot envelope

- One host and trusted operator group.
- Default one active task; at most four same-project tasks only after worktree
  mode and host/repository-specific concurrency testing.
- Prefer DAGs of 20 nodes or fewer for the pilot, although typed policy has a
  larger safe bound.
- Treat 100 durable tasks and 1,000 local timeline records per actively inspected
  project as the measured evidence points, not hard maxima.
- Keep artifacts within the enforced 20-per-task default and configured byte/
  context bounds.
- Review health, scan latency, disk growth and support-bundle truncation before
  expanding the envelope. Add a rebuildable observability index only when real
  scans demonstrate need.
