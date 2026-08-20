# Architecture overview

`ARCHITECTURE.md` owns the component inventory. Virtuoso is a single-host,
local-filesystem coordination platform: gateways resolve server-side identity,
application services intersect authorization, project policy and durable state,
stores persist project-scoped evidence, and explicit ports isolate Git, agents
and remote providers.

The universal mutation contract is:

```text
typed principal + capability
        AND effective project policy (when applicable)
        AND hard safety invariant
        AND current state/provenance
        AND explicit human action (when authority is human)
        -> one bounded, audited state transition
```

No lower layer expands authority. Profiles are defaults, observability is
read-only, advisory providers do not decide, and replay does not execute.

Current deployment boundary: one trusted host, trusted operators, controlled
repositories, local filesystem state and bounded concurrency. Distributed
workers, multi-tenant isolation and HA storage are non-goals.
