# Results

Four tiers of evidence. Only real-AWS verification counts as AWS evidence.

## Tier 1 and 2: offline (executed)
Environment: Python 3.12, hand-written in-memory fakes (F) and the moto AWS emulator (E). The Lambda service is faked in both.

| Check | Result |
|---|---|
| `pytest` | **569 passed, 92 skipped, 12 deselected** (162 s). Skips are emulator-only tests skipped under the fake backend; the 12 deselected are the `aws`-marked tests |
| Case matrix: 15 cases × 2 pairs, both backends | all match hand-written verdicts, causes, findings, excluded paths, B/B′/W/R states |
| Unsafe pair (v1→v2) | gate FAIL: 1 ROLLBACK_CRASH, 4 DROP, 2 OVERWRITE, 2 REVERT, 2 REVIEW, 2 INCONCLUSIVE, 2 PRESERVED |
| Corrected pair (v1p→v2) | gate NEEDS_ACKNOWLEDGEMENT: 0 loss, 1 REVIEW, 2 INCONCLUSIVE, 12 PRESERVED |
| Repeatability | 20 identical reports per pair on fakes, 6 on the emulator (clock case compared by verdict only) |
| Concurrency | forced overlap and 5-round race on both backends; moto race test repeated 8× without a failure |
| `ruff`, `mypy --strict` (22 source files), `shellcheck`, `sam validate --lint`, `sam build` | clean |

Honest notes: the matrix expectations were written by the same author as the engine. The emulator is not AWS. A mutation check on the IAM policy test confirmed it fails when a needed action is removed; 

**Mutation testing of the decision logic (v0.5).** 496 AST mutants of `compare.py`, `typed.py`, `gate.py` (comparison flips, and/or swaps, dropped `not`, bool flips, forced if-branches). Pass 1: 423 killed (85.3%). After adding `test_mutation_survivors_v05.py`, re-running the 73 survivors killed 61 more: **484/496 killed (97.6%)**. Two tests were added after that re-run and not re-measured. 12 survivors remain; by inspection they are mostly equivalent mutants (immutability flags, redundant guards, zero-normalisation), which is a judgement, not a proof. Reports: `docs/evidence/`. Mutation score measures how well the tests pin the code as written, not whether the rules are right.

**Independent oracle** (`test_oracle.py`, 7 property tests, 400 examples each): no disagreement with the engine after the oracle itself was corrected.

**Accessibility** (axe-core 4.10.2, Chromium, 2 reports × light/dark × 1280/375 px): 0 violations; one real overflow bug found and fixed. Automated tooling only; no screen-reader testing.


## Tier 3: Floci AWS emulator — PASSED (2026-12-18)

Environment: Floci 2.7.0 Community, Docker 29.10.2, Python 3.12.16,
AWS SAM CLI 1.175.0, region us-east-1. The stack was deployed locally
using dummy credentials and the Floci endpoint.

Published Lambda versions: 1 (unsafe v1), 2 (corrected v1p), 3 (new v2).
The CloudFormation stack, DynamoDB table, S3 bucket, IAM roles and both
Lambda functions were created in the emulator.

| Verification check | Result |
|---|---|
| identity | PASS |
| scratch_table | PASS |
| published_versions | PASS |
| explicit_invocation | PASS |
| dynamodb_types | PASS |
| lease | PASS |
| s3_reports | PASS |
| s3_public_access | PASS |
| unsafe_pair | PASS |
| corrected_pair | PASS |
| stale_rejection | PASS |
| runner_lambda | PASS |
| final_cleanup | PASS |

**Final result: 13 PASS, 0 FAIL, 0 SKIPPED — EMULATOR_ONLY.**

Evidence: `docs/evidence/floci-2026-12-18.json`

The first verification attempt experienced a transient synchronous Lambda
invocation timeout. After warming the three versions and using a 60-second
Lambda client read timeout, the complete verification passed.

This demonstrates integration with the Floci emulator, including actual
Lambda execution and S3 report publishing. It is not proof of behavior
on real AWS.

## Tier 4: real AWS — NOT RUN


Run `backstep verify-aws --with-runner` and `pytest -m aws`, then copy the table from the evidence file here. Until then every row is "not run".

| Check (verify-aws name) | Result |
|---|---|
| identity, scratch_table | not run |
| published_versions, explicit_invocation (ExecutedVersion) | not run |
| dynamodb_types, lease | not run |
| s3_reports (encryption, probe removed and proven gone), s3_public_access | not run |
| unsafe_pair, corrected_pair (verdicts match expectations) | not run |
| stale_rejection, final_cleanup | not run |
| runner_lambda (S3 report published) | not run |
| 20-run repeatability on AWS | not run |

Unverified assumptions that this run will settle: published versions persist; reserved concurrency accepted on a new account; `ExecutedVersion` present on every invoke; runner role is sufficient (it has `UpdateItem`, `ListBucket` after the v0.2 fix); `ListBucket` prefix condition behaves as intended; SSE headers accepted by the bucket.
