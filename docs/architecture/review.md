# Review boundary

Validation produces snapshot-bound evidence. Advisory reviewer output is typed,
bounded, redacted and stored as a suggestion; confidence never converts it into
a human decision. Reviewer routing excludes the implementer and cannot grant a
capability.

Human review requires an authenticated principal with the review capability,
fresh validation and the exact workspace snapshot. Accepted, rejected and
rework records are immutable history. Acceptance does not publish.

Validation evidence is not inferred from an empty run. Mutation-required work is
`not_configured` when its selected operator profile has zero checks; read-only or
explicitly exempt work is `not_required`; only executed successful checks are
`passed`. Required failures remain `failed` or `error`. Snapshot, acceptance, and
publish gates consume these typed meanings instead of treating zero checks as a
pass.

Workspace completion, validation fingerprinting, bounded review diff, snapshot
staging, and downstream publish all share the same product path classification.
Generated Python runtime paths (`__pycache__`, `*.pyc`, and `*.pyo`) are preserved
for diagnosis but excluded from product evidence and commits.
