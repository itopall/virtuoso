# Local publish boundary

Task and plan publish are explicit application services. They require typed
principal capabilities, effective publish policy, accepted review, passed and
fresh validation, exact snapshot provenance and a clean/stable target.

Preflight never publishes. Publish serializes repository metadata operations,
uses isolated integration state, and advances the target only through an exact
checked commit. Reconciliation recognizes a uniquely attributable existing
merge; it never guesses. Agents cannot publish and successful execution never
auto-publishes.
