# Pilot smoke and soak

The CI-safe smoke uses fake deterministic agents/providers, temporary
repositories, no network, no real LLM, no systemd privilege, and no remote
mutation:

```bash
python3 scripts/run_pilot_smokes.py --output /tmp/pilot-smokes.json
python3 scripts/run_pilot_soak.py --profile quick --output /tmp/pilot-soak.json
```

Its five groups cover clean host/config plus single-task review/local publish,
human-approved A+B→C DAG, controlled delegation/artifact continuation, exact
crash reconciliation, and disabled remote gates. The clean group includes a
quiescent backup/verify/empty-root restore drill. Recovery includes a sanitized,
fingerprinted support-bundle export.

For an operator-run extended fake soak:

```bash
python3 scripts/run_pilot_soak.py --profile extended --iterations 100 \
  --pause 1 --dag-frequency 5 --delegation-frequency 10 \
  --failure-injection-frequency 10 --output /var/lib/virtuoso/pilot-soak.json
```

The harness bounds iterations and task-count inputs. It reports completed test
operations, unexpected failures, reconciliation coverage, health result,
before/after project-tree bytes, elapsed durations, cleanup=false, network=false,
LLM=false, remote-mutation=false, and a deterministic content fingerprint.
Failure-injection coverage uses safe fake lifecycle/journal/provider cases; it
never corrupts a real repository.

Pass requires no invariant failure, no duplicate unsafe side effect, no
unexplained quarantine, no unfinished journal after reconciliation, understood
nonnegative disk growth, and an acceptable health result. Expected injected
failures need not be zero. The quick harness is preparation evidence, not a real
multi-hour host soak and not `PILOT VALIDATED`.

Do not add an observability index unless measurements show project-local scans
are a material bottleneck. Preserve-first histories require external capacity
monitoring and operator-reviewed cleanup eligibility; the soak never cleans.
