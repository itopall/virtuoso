# Critical invariant matrix

The executable inventory is `virtuoso/core/invariants.py`; this table is its
operator-facing map. The curated runner validates these references with
`python3 scripts/run_invariant_tests.py`. The full suite remains authoritative.

| ID | Invariant | Enforced at | Positive / negative evidence | Failure mode |
|---|---|---|---|---|
| INV-001 | Agent cannot human-review own work | Authorization, review service | human authoritative review / misconfigured agent denial | Deny; review unchanged |
| INV-002 | Advisory AI cannot make human decisions | Advisory review, ReviewStore | looks-good remains advisory / needs-changes cannot mutate | Suggestion only |
| INV-003 | Agent cannot publish | Authorization, task/plan publish | operator role separation / agent publish denial | Deny; canonical unchanged |
| INV-004 | Agent cannot remote push | Authorization, RemoteDeliveryService | explicit idempotent push / agent hard denial | Deny before provider |
| INV-005 | Virtuoso cannot remote merge | Remote service/provider contract | merged state observation / no gateway merge action | No entry point |
| INV-006 | No force/direct-target push | Git remote provider, hard policy | bare-repo dedicated push / argv safety test | Reject; no remote change |
| INV-007 | No automatic plan approval | PlanService, authorization | controlled plan flow / confidence-one remains proposal | No task release |
| INV-008 | No automatic artifact trust | ArtifactService, authorization | accepted evidence / proposal needs human | Draft remains untrusted |
| INV-009 | No recursive autonomous delegation | Delegation service/limits/policy | exact human materialization / depth recursion inert | No support task |
| INV-010 | Running context immutable | run tracker/context/store | policy freeze / after-claim amendment rejected | Attempt fingerprint retained |
| INV-011 | Accepted snapshots immutable | review/workspace/plan stores | idempotent acceptance / published history preserved | Append/supersede only |
| INV-012 | Project policy cannot expand authority | policy, auth, system bounds | allowlist narrows / hard override rejected | Effective policy unchanged |
| INV-013 | Authorization and policy both required | application services | intersection test / policy blocker test | Either denial blocks |
| INV-014 | Canonical repo protected before publish | worktree/publish VCS | parallel isolated execution / dirty target block | Canonical preserved |
| INV-015 | Remote requires local publish | remote service + publish stores | plan provenance / unpublished source rejected | No provider call |
| INV-016 | Replay never executes | observability/replay models | deterministic replay / agent export denial | Evidence only |
| INV-017 | Observability never changes routing | observability/router | timeline read / advisory cannot reroute | Projection only |
| INV-018 | Support tasks do not mutate DAG | delegation/plan stores | delegation smoke / support-not-node test | Separate link only |
| INV-019 | Superseded plan releases no work | scheduler/plan/delegation | controlled replan / superseded reconciliation | No new release |

Each row has at least one named positive and negative test reference in the
code-backed record. Several tests intentionally cover both the allowed path and
the forbidden transition in one scenario.
