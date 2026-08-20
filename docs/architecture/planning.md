# Planning boundary

Planner output is a typed DAG proposal. Structural validation rejects unknown
agents/capabilities, duplicate or cyclic edges and oversized output. An
authorized human decides and separately activates an approved version.

The scheduler releases work only from the active version and only after exact
dependency acceptance. Controlled replanning creates a new version; accepted
reuse carries exact snapshot provenance, running/review-pending work blocks
activation, and a superseded version releases no new work. Policy changes mark
old plan evidence stale but never rewrite the approved DAG.
