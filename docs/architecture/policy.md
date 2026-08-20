# Project policy boundary

Project policy answers which project rules constrain an otherwise authorized
action. Built-in safe defaults, a closed workflow profile and bounded overrides
resolve deterministically below hard invariants and system upper bounds.

Policies are typed, strict-schema, versioned and immutable. Draft has no runtime
effect. Human activation is capability-gated and journaled; the old version is
superseded and the exact current pointer is reconciled. Attempts freeze a policy
fingerprint and plans retain the approval fingerprint. Policy can narrow but
cannot grant capability, approve or execute.
