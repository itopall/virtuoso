# ADR 0012: Principal and capability authorization boundary

## Context

Review and publish decisions were attributed to gateway-specific strings such
as `web-operator`. Those strings provided an audit label but did not establish
who the actor was, which operations it could perform, or which projects it could
affect. Gateway-only checks would also let a future CLI or direct service caller
become a confused deputy for an agent.

## Decision

Introduce a typed `Principal`, central capability registry, strict JSON role and
principal configuration, project scopes, and application-level
`AuthorizationService`. Roles expand to explicit capabilities without
inheritance. High-risk validation, snapshot, review, and publish methods require
a principal and enforce the same policy used by gateways.

New decision events carry stable principal ID, type, source, and capability.
High-risk denials produce bounded audit events. Legacy reviewer and authorizer
strings remain readable.

## Why capability authorization

Operation-specific capabilities express the actual boundary more precisely than
gateway names or broad administrator booleans. They allow read, proposal,
review, and target mutation rights to vary independently.

## Why roles are only convenience mappings

Roles reduce repetition, but authorization evaluates their expanded capability
sets. Avoiding inheritance and a policy DSL keeps startup validation, audit
reasons, and future migrations predictable.

## Why reviewer and publisher are separate

Accepting a snapshot answers whether the change is wanted. Executing publish
authorizes mutation of a shared target after integration checks. Separating
`review.decide` and `publish.execute` prevents acceptance from becoming an
implicit merge. Local policy may explicitly grant both roles to one human; no
two-person rule is imposed.

## Why service-level enforcement

Button visibility and command checks improve UX but are not security controls.
`CoordinationService` and `PublishService` enforce sensitive capabilities so a
crafted POST, future CLI, internal caller, or agent cannot bypass a gateway.
Both layers share one policy engine.

## Why Web resolver is not full authentication

The local Web gateway resolves one configured principal server-side. Request
fields cannot select another identity. This fits a trusted loopback operator but
does not prove remote HTTP-client identity. External binding without explicit
authorization configuration disables review and publish decisions.

## Telegram identity model

`ALLOWED_USER_ID` remains the authenticated-sender check. Its numeric ID then
resolves to `telegram:<id>`, and each command requires its capability. An allowed
sender without a grant gets a short denial; an unallowed sender retains the
existing silent rejection.

## Agent restriction

Agents may execute code or produce future advisory review suggestions. They
cannot receive or exercise review-decision and publish-execution capabilities.
Configuration validation and runtime authorization both defend this invariant,
preventing self-approval and confused-deputy paths.

## Project scope

Principal grants contain explicit project names or the sole wildcard `*`.
Global resources are evaluated without a project. This supports per-project
authority without multi-tenant identity infrastructure.

## Audit identity

Decisions store principal identity rather than mutable role names. Policy changes
affect future authority but cannot rewrite who made an earlier decision. Denials
contain only bounded identity, capability, resource, project, and reason fields.

## External Web limitation

Capability authorization is not Internet-facing authentication. External
exposure still needs a future authenticated session or identity provider. This
decision adds no password, token, OAuth, JWT, SSO, LDAP, or database-user system.

## Rejected alternatives

- Keep `web-operator` and `telegram-operator`: no enforceable authority or scope.
- Check only in gateways: direct service calls bypass policy.
- Make review acceptance imply publish authority: violates separation of duties.
- Give agents operator roles: enables self-approval.
- Build role inheritance or a policy DSL: unnecessary local complexity.
- Accept config typos: turns mistakes into unintended policy.
- Add OAuth/JWT now: expands this boundary into a separate auth platform.

## Consequences

Identity, capability, scope, and audit attribution are explicit and testable.
Configuration errors fail at startup; sensitive direct calls require principals;
and UI actions may be hidden without relying on hiding for security. Local Web
identity remains a trust assumption, policy reload requires restart, and
multi-person approval remains future work.
