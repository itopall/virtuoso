# V2 Independent Black-Box Verifier (`NEW_INDEPENDENT_TESTS`)

> **Provenance:** Newly written V2 independent verifier suite (`NEW_INDEPENDENT_TESTS`). The original V1 suites (`/tmp/analysis_task1` 21 tests and `/tmp/benchmark-verifier` 25 tests) were lost during `/tmp` cleanup (`MISSING`).

## Isolation & Fairness Rules
- **Never mounted into candidate agent sandboxes.**
- Executes Task 1 domain checks in an isolated `python3 -B` subprocess (`PYTHONDONTWRITEBYTECODE=1`) importing only the public `stock_reserve.models` contract.
- Executes Task 2 and Task 3 checks against a subprocess `stock_reserve.server` listening on an ephemeral loopback port (`127.0.0.1:<port>`).
- Stage-aware: `--stage task1` marks Task 2 & Task 3 checks as `NOT_APPLICABLE` instead of failing or faking `PASS`.

## CLI & Exit Code Contract

```bash
python3 -B benchmarks/virtuoso-vs-ordewell/verifier/verify_benchmark.py \
  --workspace /path/to/candidate \
  --stage task1 \
  --json-out /path/to/report.json
```

- `exit 0`: All applicable checks for `--stage` passed.
- `exit 1`: One or more applicable checks failed (e.g., negative control on incomplete starter).
- `exit 2`: Invalid arguments, missing workspace, or verifier configuration error.

## Self-Test (No Model Calls)

```bash
python3 -B benchmarks/virtuoso-vs-ordewell/verifier/verify_benchmark.py --self-test
```

`--self-test` verifies both:
1. **Negative control:** The untouched `starter/stock-reserve-service/` fails `task1`, `task2`, `task3`, and `all` (`exit 1`).
2. **Positive control:** A temporary compliant reference implementation passes all stages (`exit 0`), and `--stage task1` marks Task 2/3 checks as `NOT_APPLICABLE`.
