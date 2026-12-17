# Changelog

## 0.5.0
Evidence-hardening release. No engine behaviour changed; one reporting layout fix.
* **Mutation testing of the decision logic** (`tools/mutation_check.py`; 496 mutants of `compare.py`, `typed.py`, `gate.py`). Pass 1 killed 423 (85.3%); the 73 survivors showed unpinned input-validation, precondition and acknowledgement branches. `tests/unit/test_mutation_survivors_v05.py` (98 tests) was added. A re-run of only the survivors killed 61 of 73, so **484/496 (97.6%) are killed**; two more tests were added after that re-run and were not re-measured. The 12 remaining survivors are judged (by reading, not proof) to be mostly equivalent mutants. Raw reports: `docs/evidence/`.
* **Independent oracle** (`tests/offline/test_oracle.py`): a separately written plain-Python implementation of the unit and whole-item rules, compared with the engine on Hypothesis-generated cases, with a guard that every verdict is actually exercised. It found no engine bug (its own first drafts were wrong, which is why it was reviewed against `docs/ALGORITHM.md`).
* **Accessibility audit** (`tools/a11y_audit.py`, axe-core in Chromium). Found a real defect: the HTML report scrolled horizontally at 375 px. Fixed in the template; 0 axe violations and no horizontal scroll in light/dark at 1280 and 375 px. Regression test `tests/offline/test_report_layout.py` (skipped where Playwright is not installed; the CSS rule is also checked as text).
* **Operator IAM policy** `docs/OPERATOR_POLICY.json` for whoever runs the CLI, with `tests/unit/test_operator_policy.py` mapping every boto call in the source to an action (it caught that `TransactGetItems` needed mapping). Text coverage only; IAM has never been evaluated by AWS.
* Removed a stale `type: ignore`. Engine 0.5.0, schema unchanged (4). Tests 462 → 569 passed.

## 0.4.0
Two defects found in 0.3, each with regression tests and mutation checks (`tests/offline/test_attempts_v04.py`, `tests/offline/test_s3_cleanup_v04.py`).
1. **Stale results accepted as the current execution.** The CLI polled `runs/<id>/status.json` and downloaded `report.json` by run id, so a run id that had finished before (or failed before) made a runner that never started, or crashed early, look like a result. Now every start carries a unique **attempt id** (required in the runner event, validated). The runner records `runs/<id>/attempts/<attempt>.json` (STARTED, then one terminal state; terminal records are never overwritten, so a redelivered attempt cannot run later). The CLI waits only for its own attempt's record and accepts a report only if it was produced by that attempt, matches the digest recorded for it, and is bound to the manifest the CLI computed itself. A finished run started again is `DUPLICATE_COMPLETE`: nothing executes, the CLI refuses unless `--accept-existing`, and then says whose results they are. Case results and reports record the attempt that produced them (`integrity.attempt_id`, `integrity.case_attempts`). A failed or rejected attempt never overwrites the status of a finished run; rejections are keyed by attempt. `backstep report` refuses a `report.json` that does not match the digest in `status.json`. A runner that stops reporting progress is detected per attempt.
2. **S3 verification could pass with residue.** A failed probe delete was written into the evidence and the check still said PASS. Now the probe key is unique, the object is removed (by version on versioned buckets) and its absence is proven (`HEAD` 404, and no leftover versions or delete markers on versioned buckets); a failed or unconfirmable removal is a FAIL that keeps the partial evidence; cleanup is also attempted when an earlier step of the check failed.
* **Teardown.** `scripts/teardown.sh` no longer uses `aws s3 rm` (current versions only). New `python -m backstep.teardown empty` removes every version and delete marker and verifies emptiness, refusing a whole-bucket empty unless `--whole-bucket` is given. The SAM-managed artifact bucket (`aws-sam-cli-managed-default`, created by `sam deploy --resolve-s3`) is shared and outside this stack: deploy now uploads under the prefix `<stack>/`, teardown removes only that prefix, and deleting the shared bucket needs `--delete-sam-artifact-bucket` plus typing the bucket name.
* Engine 0.4.0, schema 4 (stored 0.3 results are rejected as stale). Tests 399 → 462 passed.

## 0.3.0
Fixes for six defects found by auditing the 0.2 source. Each has regression tests (`tests/unit/test_hardening_v03.py` and extensions); each fix was mutation-checked (reverting it makes its tests fail).
1. **Whole-item findings are confirmed.** Rules I2, I4 and I5 (item deleted/resurrected/dropped) were never re-checked by the repeat run, so a one-off deletion became a `POTENTIAL_DROP`. They now become `INCONCLUSIVE` (`CONFIRM`) unless the repeat agrees.
2. **Reserved lease namespace.** Events and seeds may no longer contain `__backstep` anywhere (keys, values, nested); the state store refuses to read or write reserved keys; a function that deletes or overwrites the lease item stops the run (`LockLostError`).
3. **Timeout safety.** A target function or version whose timeout exceeds the configured one is refused (was a warning). A case is only started when the worst-case time for it (`Settings.case_budget_seconds`) remains.
4. **Resume integrity.** Every case document and the report carry a SHA-256 digest; stored documents are validated (digest, manifest binding, recorded invocations, readable result) before reuse; a case stored without a proven cleanup is run again; a completed run is only returned after verifying the report and all case files. The manifest now also binds function ARN, revision id, timeout, case order and invoke settings; the config fingerprint covers package type, KMS key, DLQ, VPC, tracing and ephemeral storage.
5. **Non-destructive `verify-aws`.** It refuses a non-empty scratch table, holds the table lease for probe checks, uses direct probe operations (no stray-deleting reset), removes its S3 probe object, and requires hand-written expectations. Statuses: `VERIFIED` only if nothing failed or was skipped on `aws`; emulator runs are `EMULATOR_ONLY`; skipped checks make it `PARTIAL`; a non-empty table is `REFUSED`. The old `all_passed` ignored skipped checks.
6. **Async delivery.** Runner events expire after 60 s (`MaximumEventAgeInSeconds`) and are never retried; a duplicate delivery of a finished run is a no-op, a duplicate of a running run is ignored without touching its status (`DUPLICATE_IGNORED`), a different run is rejected and recorded. The CLI checks the async invoke was accepted (202) and detects a runner that stopped updating its status.
* Engine 0.3.0, schema 3 (old stored results are rejected as stale). Tests 310 → 399.

## 0.2.0
* Run manifest binds results to versions, code hashes, config fingerprints, case inputs, settings and engine; stale or orphan results are rejected on resume.
* Table lease (DynamoDB item) for run isolation; lease renewed before every step; lost lease stops the run without touching the table.
* Verified cleanup: clean at start, proven empty after every case; `CLEANUP_FAILED` stops the run; PRESERVED downgraded when cleanup is unproven.
* `runner.execute` (testable runner logic); duplicate async delivery resumes instead of re-running.
* `backstep verify-aws` end-to-end evidence command; `backstep preflight`; `--json`; environment label (`aws` / `emulator` / `offline-simulation`) in every report.
* IAM fixes found by a new policy test: runner needs `dynamodb:UpdateItem` (lease) and `s3:ListBucket` (404 vs 403).
* Input limits, reserved key prefix, symlink refusal; S3 `ExpectedBucketOwner` and SSE on writes.
* Tests: 114 → 310 (moto emulator matrix, concurrency, failure recovery, DynamoDB types, 20-run repeatability, false-positive guards, template policy).
* Fixed: local run output path printed wrongly in 0.1.0; cleanup now leaves the table empty.

## 0.1.0
First MVP.
