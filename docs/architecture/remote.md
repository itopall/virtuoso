# Remote delivery boundary

Remote delivery begins only from a completed local publish. System feature
gates, project policy, authorization, human principal type, preflight and domain
state must all pass. Concrete Git/GitHub providers are selected in
`bootstrap.py`, not in the application service.

Git push targets one validated dedicated branch with an exact source commit and
never uses force or the target branch. PR creation is a separate explicit
action. Virtuoso has no remote merge operation. Push/PR uncertainty is exposed
with journal intent and normalized provider evidence; reconciliation observes
and binds exact remote state without repeating an unsafe side effect.
