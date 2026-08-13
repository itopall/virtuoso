# ADR 0016: Advisory task requirement analyzer

## Context

ADR 0015 separated deterministic task-requirement resolution from agent
routing. Natural-language analysis can help an operator choose capability
metadata, but allowing model output to enter routing directly would erase the
authoritative boundary and make agent selection nondeterministic.

## Decision

Add a vendor-neutral `TaskRequirementAnalyzer` port, strict typed suggestions,
an independently configured CLI adapter, append-only suggestion/decision
history, source freshness checks, and explicit operator accept/modify/reject
actions. Suggestions never affect routing until an authorized, pre-claim
operator decision links accepted metadata to task state. The existing resolver
then composes it deterministically and the existing router remains unchanged.

## Why advisory only

Analyzer output is an interpretation, not project policy or operator intent.
Keeping it advisory makes uncertainty visible and prevents a model from
selecting the agent that will execute code.

## Why operator acceptance

Capability metadata changes scheduling eligibility. The project-scoped
`requirements.decide` capability provides a human authorization boundary and
durable principal identity. Agent principals are forbidden from analysis and
decisions even if an authorization role is misconfigured.

## Why structured output

A single strict JSON schema admits only known capabilities, a closed task-kind
enum, bounded confidence, and a concise reason. Free-form extraction would
reintroduce hidden heuristics and invented capability names. Hidden reasoning
is neither requested nor stored.

## Why no keyword heuristics

Keyword and regex classification is language-dependent, brittle, and difficult
to reproduce as a meaningful policy. Prose reaches only the explicitly invoked
analyzer adapter. Resolver and router still do no text inspection.

## Why no automatic acceptance

Confidence is advisory metadata with no calibrated operational meaning. Even
1.0 does not update task metadata, trigger resolution, create a workspace, or
route an agent. Analysis is never invoked automatically on submission,
retry, or rework.

## Why analyzer failures do not block tasks

Analysis is optional. Unavailable executables, timeouts, nonzero exits, invalid
JSON, and schema violations create bounded failed records but leave the task
queued. Existing explicit/project/default requirements remain sufficient for
normal execution.

## Provenance

Original suggestion output and operator decisions are separate immutable
records. Accepted task state links both IDs, and resolutions identify
`accepted_advisory:<suggestion-id>` sources. The analyzer name/version and
operator principal are recorded as distinct identities.

## Composition version

Resolved requirements declare `composition_version: 1` for the
system-default/project-policy/task-metadata/accepted-advisory contract. This is
separate from record schema and project-policy fingerprint, allowing future
composition changes without making old history ambiguous.

## Security and context limits

The generic CLI adapter uses `ProcessRunner`, argv, a single prompt placeholder,
and a bounded timeout—never `shell=True`. Prompt context is limited to bounded
task text, project name, known capability names, policy summary lists, and the
output contract. Authorization configuration, environment secrets, tokens, Git
credentials, repository content, and history are excluded. Output, reason, and
failure strings are bounded.

## Source freshness

Suggestions fingerprint task Markdown and explicit routing metadata. Decisions
are permitted only while queued and never claimed; acceptance rechecks the
fingerprint under the task lock. A description or metadata change makes earlier
advice stale. An append-before-link crash leaves a non-authoritative decision:
only the task-state link can affect resolution.

## Future LLM/planner integration

Additional advisory providers may implement the same port and composition
versioning may evolve. Any planner or model remains outside deterministic
routing until a separately designed acceptance policy exists. This ADR does not
enable a planner, decomposition, DAG, reviewer agent, voting, or learned router.

## Rejected alternatives

- Direct LLM-to-router output: removes operator authority and determinism.
- Confidence threshold auto-acceptance: treats an uncalibrated score as policy.
- Free-form parsing or prompt keyword tables: brittle and typo-prone.
- Reusing coding-agent adapters/worktrees: grants unnecessary execution context.
- Storing only the final modified values: destroys original suggestion history.
- Mutating suggestions in place: obscures who changed model output.
- Automatic analyzer retry: adds an implicit external loop to task submission.
- Hard-coded vendor CLI argv: risks stale contracts; no vendor is enabled by
  default.

## Consequences

Operators gain explainable requirement advice, comparison history, deterministic
preview, and explicit decisions without weakening downstream routing. The
system adds one optional subprocess and two small append-only record types.
Suggested metadata can become stale and requires another analysis. The current
generic adapter requires explicit local configuration and does not provide a
ready-made vendor command.
