# Security boundary

All external text is data: gateway values are schema/size checked and HTML
escaped; provider prompts are bounded and redacted; paths and Git refs are
validated before use; subprocesses receive argv arrays and explicit working
directories. Agent/provider output never carries human authority.

Authorization determines principal capability. Project policy narrows project
behavior. Domain services validate freshness and provenance. Human confirmation
triggers high-risk actions. Secrets are configuration inputs and must not enter
durable records, replay or support bundles. See `docs/SECURITY_MODEL.md` for the
full trust/threat model.
