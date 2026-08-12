# AUTHORIZATION IMPLEMENTATION REPORT

## 1. Summary

Virtuoso now has a typed, config-driven, project-scoped authorization boundary.
Gateway labels such as `web-operator` no longer authorize business operations.
Web and Telegram resolve stable principals server-side; sensitive service calls
require those principals; reviewer, publisher, and agent rights are independent;
and durable review/publish/audit events retain the acting identity.

## 2. Files added

- `config/authorization.json`
- `virtuoso/core/authorization.py`
- `virtuoso/storage/authorization_policy.py`
- `virtuoso/gateways/identity.py`
- `tests/test_authorization.py`
- `docs/decisions/0012-principal-capability-authorization.md`
- `AUTHORIZATION_IMPLEMENTATION_REPORT.md`

## 3. Files modified

- `virtuoso/bootstrap.py`, `virtuoso/configuration.py`
- `virtuoso/core/events.py`, `virtuoso/core/outbox.py`
- `virtuoso/core/task_service.py`, `virtuoso/core/publish.py`
- `virtuoso/gateways/web.py`, `virtuoso/gateways/telegram.py`
- `tests/test_configuration.py`, `tests/test_gateways.py`
- `tests/test_publish.py`, `tests/test_reviews_snapshot.py`, `tests/test_smoke.py`
- `ARCHITECTURE.md`

## 4. Principal architecture

`Principal` is a frozen typed value resolved before gateway operations reach the
application layer. `AuthorizationService` evaluates the principal, capability,
and optional project. Gateway source is identity metadata, not authority.

## 5. Principal schema

The model contains `principal_id`, `principal_type`, `display_name`, `source`,
`authenticated`, and immutable bounded `attributes`. Supported types are
`operator`, `service`, `agent`, and `system`; sources are `web`, `telegram`,
`cli`, `agent`, and `system`.

## 6. Capability registry

One enum defines task, workspace, validation, review, publish, issue,
supervisor, code-execution, and advisory-review capabilities. Unknown config
names fail startup, preventing typos from silently granting or dropping rights.

## 7. Role model

Roles are explicit capability lists with no inheritance. The sample defines
`viewer`, `operator`, `reviewer`, `publisher`, and `coding-agent`. Empty roles,
duplicates, unknown roles, and invalid agent grants are rejected.

## 8. Project scope

Each principal has either explicit project names or sole wildcard `*`.
Capability checks include the selected project; supervisor-style global
resources use no project scope. A tested Project A grant cannot mutate Project B.

## 9. Authorization service

`authorize` returns a typed decision containing allowed state, reason,
capability, principal, and resource scope. `require` raises controlled
`AuthorizationDenied`. A static policy port keeps policy evaluation independent
from JSON loading and gateway frameworks.

## 10. Service enforcement

Snapshot, manual revalidation, review decisions, publish proposal/preflight,
publish authorization/execution, and publish cancellation require a principal.
Task mutations enforce capabilities whenever invoked from an authenticated
gateway. `PublishService` independently enforces publish rights, so gateway
bypass cannot merge.

## 11. Web principal resolution

`VIRTUOSO_WEB_PRINCIPAL` selects a configured principal through
`ConfiguredWebPrincipalResolver`. The resolver accepts no request data. Crafted
form/query principal fields cannot select an administrator. Denials return HTTP
403, and action buttons are omitted when the project capability is absent.

## 12. Telegram principal resolution

The existing `ALLOWED_USER_ID` sender check remains unchanged. Allowed senders
normalize to `telegram:<numeric-id>` and then pass command-specific capability
checks. Unknown/ungranted principals receive a short Turkish denial; Telegram
still has no publish mutation command.

## 13. Agent authorization boundary

Agents may hold `code.execute` and `review.suggest`. Configuration validation and
runtime policy both prohibit agent review decisions and publish
execution/cancellation. Thus an agent cannot approve and merge its own output.

## 14. Review authorization

Acceptance uses `review.decide`; rework and rejection have separate
capabilities. Snapshot uses `workspace.snapshot`, and manual validation uses
`validation.run`. New review records store the stable principal ID and type.

## 15. Publish authorization

`publish.propose`, `publish.preflight`, `publish.execute`, and `publish.cancel`
are separate. A ready proposal still requires explicit `publish.execute` and
browser confirmation. `authorized_by` stores the publisher principal ID; no
automatic merge behavior was introduced.

## 16. Audit identity

Mutation payloads include `principal_id`, `principal_type`,
`principal_source`, and capability. Review/publish outbox rebuilds preserve the
durable principal ID. Historical identity remains unchanged if roles later
change.

## 17. Authorization denied behavior

High-risk denials emit one bounded `authorization.denied` audit event containing
principal, capability, project, resource, and normalized reason. Request bodies,
headers, cookies, tokens, and policy contents are excluded. Denied operations do
not mutate resource state.

## 18. External Web safety

The Web model remains local-first, not full authentication. Missing config uses
a compatibility policy without publish permissions. For an external bind with
no explicit policy, review decisions are also disabled. A configured policy is
still not a substitute for remote-client authentication.

## 19. Configuration

Strict schema-v1 JSON is loaded from `VIRTUOSO_AUTHORIZATION_CONFIG`, or from
repository-local `config/authorization.json` when present. The loader validates
duplicates, known capabilities/roles, principal IDs, nonempty roles, project
scope, wildcard rules, and agent restrictions. Policy reload requires restart.

## 20. Backward compatibility

Legacy `web-operator` reviewer strings and existing publish authorizer strings
remain readable without migration. Existing task, workspace, validation,
review, publish, supervisor, and outbox histories are unchanged. Safe bootstrap
keeps local task/review use available when no authorization file exists.

## 21. Tests added

Nine tests were added across authorization and publish suites. They cover strict
config validation, role mapping, project scope, reviewer/publisher separation,
agent denial, service enforcement, Web spoof resistance, Telegram identity,
external-Web safety, legacy records, denial audit, and required principals.

## 22. Full test results

`python3 -m unittest discover -s tests -q`:

```text
Ran 179 tests in 34.278s
OK (skipped=1)
```

The skip is the pre-existing loopback-socket smoke blocked by the current
sandbox. The expected audit-failure and conservative PID fixture messages were
observed; neither is a suite failure.

## 23. Role separation smoke

A real temporary Git repository exercised execution, validation, snapshot, and
review under `operator:reviewer`. The reviewer accepted the snapshot but direct
publish was denied. `operator:publisher` proposed, preflighted, and published the
same snapshot. The merge occurred only on the publisher action; review record,
`authorized_by`, and `publish.completed` identities matched their principals.

Result: PASS.

## 24. Project scope smoke

Two durable projects were created. A principal scoped only to Project A could
perform the authorized mutation there. The same mutation on Project B raised
`AuthorizationDenied`, kept task state unchanged, and wrote one bounded denial
audit record.

Result: PASS.

## 25. Git commits

- `17e179f feat: enforce principal capability authorization`
- `c0117b3 docs: define principal authorization boundary`
- Final report commit: `docs: add authorization implementation report`

## 26. Remaining risks

- Local Web principal resolution trusts the process/bind boundary and is not
  remote-user authentication.
- Policy changes require restart; there is no live reload or decision-policy
  hash stored in records.
- A human may hold reviewer and publisher roles simultaneously; no mandatory
  two-person rule exists.
- Existing legacy identity strings lack recoverable principal source metadata.

## 27. Deliberately not implemented

OAuth, JWT, passwords, SSO, LDAP, GitHub/Google login, database users, Redis,
distributed workers, planner/DAG/routing, AI reviewer invocation, automatic
merge, automatic conflict resolution, remote push, and cleanup/retention were
not implemented.

## 28. NEXT_FIXES

- Add a dedicated trusted CLI resolver when a first-class mutation CLI exists.
- Surface authorization config diagnostics in an operator-only health view.
- Add policy ID to future high-risk audit payloads if operational debugging
  demonstrates a need.

## 29. NEXT_ARCHITECTURE

- Introduce a real authenticated Web session/provider boundary before external
  multi-user deployment.
- Evaluate optional two-person review/publish separation as an explicit policy,
  without changing capability names.
- Define controlled policy reload with atomic snapshot semantics.

## 30. NEXT_FEATURES

- Advisory reviewer-agent output restricted to `review.suggest`.
- Operator-facing role/project policy inspection without secret disclosure.
- Authenticated API/CLI gateways reusing the same principal resolver and service
  authorization ports.
