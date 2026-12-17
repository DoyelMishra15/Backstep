# Architecture

```
 developer ──backstep run──▶ CloudFormation outputs (names, never from user input)
     │
     ├── --local: engine runs on your machine ─┐
     └── default: S3 inputs/<run>/cases.json ──▶ Runner Lambda (async, retries off, reserved concurrency 1)
                                                 │  verify_scratch_table (ARN, ACTIVE, key schema, tag, ≤200 items)
                                                 │  preflight (numeric versions, Active, TABLE_NAME == scratch, code/config differ)
                                                 ▼
                                   ┌──────────────────────────── per case ───────────────────────────┐
                                   │ reset I → invoke OLD v (B) ─ reset I → OLD (B')                  │
                                   │ reset I → invoke NEW v (W) ─ reset W → OLD (R) [+ confirm run]   │
                                   │ capture after each step (known keys: consistent reads)           │
                                   │ evaluate (pure) → verdicts → cleanup (table left empty)          │
                                   └───────────────────────────────────────────────────────────────────┘
        Target Lambda (published versions 1,2,3…) ◀── Invoke Qualifier=N, ExecutedVersion asserted
        Scratch DynamoDB table (tag backstep-scratch=true) ◀── target role: item ops on this table only
                                                 │
                                                 ▼
                         S3 runs/<run>/{status,cases/*,summary,report}.json + report.html (private, SSE, 7-day expiry)
```

## Integrity and isolation (v0.2)

1. `lease.acquire()`: conditional PutItem of `__backstep_lock__` in the scratch table (`attribute_not_exists OR expires_at < now - skew`). Refused → `LockHeldError`, nothing else happens.
2. Manifest: build from versions, code hashes, config fingerprints, case hashes, settings and engine version; compare with `runs/<id>/manifest.json` if present (mismatch → `StaleRunError`, results untouched); no manifest but case files present → rejected.
3. Table must hold nothing but the lease item.
4. Per case: `lease.renew()` (conditional on our token) before every reset and invocation; losing the lease raises `LockLostError` and the run stops without cleanup (the table now belongs to someone else).
5. After each case: reset the footprint to empty and prove the whole table is empty; failure → stop, state `CLEANUP_FAILED`, gate never PASS.
6. Final proof of an empty table, report, release the lease (conditional on our token).

## Attempts (v0.4)
A run id names an experiment; an *attempt* is one start of it. The caller (CLI or `verify-aws`) generates an attempt id and sends it in the runner event. The runner writes `runs/<run_id>/attempts/<attempt_id>.json` (STARTED, then COMPLETE / PARTIAL / CLEANUP_FAILED / FAILED / REJECTED / DUPLICATE_IGNORED / DUPLICATE_COMPLETE). The caller waits for that record, then fetches `report.json` and accepts it only if `integrity.attempt_id` equals its own attempt, its SHA-256 equals the digest in the record, and its manifest digest equals the one the caller computed from the real Lambda versions and its own case files. `DUPLICATE_COMPLETE` means nothing ran and the stored report belongs to `reused_attempt`; it is shown only with `--accept-existing`. Module: `attempt.py`; runner side in `runner.execute`; caller side in `cli.run_remote`.

## Modules

| Module | Responsibility | Touches AWS |
|---|---|---|
| `typed.py` | DynamoDB typed values, exact Decimal equality, ABSENT vs NULL, plain-JSON loader | no |
| `compare.py` | rules → verdicts for one case (pure, deterministic) | no |
| `gate.py` | PASS / FAIL / NEEDS_ACKNOWLEDGEMENT / INCOMPLETE | no |
| `cases.py` | case file schema and validation | no |
| `lock.py` | table lease (DynamoDB item, or in-memory for tests) | DynamoDB |
| `manifest.py` | run binding and stale-result detection | no |
| `verify.py` | end-to-end evidence checks for a deployed stack | all |
| `state.py` | reset/capture/verify of the scratch table, table safety checks | DynamoDB |
| `invoker.py` | invoke by numeric qualifier, ExecutedVersion check, retry policy | Lambda |
| `preflight.py` | describe and verify both versions | Lambda |
| `experiment.py` | one case end to end, fault handling, quarantine | via interfaces |
| `runner.py` | all cases, progress, resume, partial runs, Lambda entry point | via interfaces |
| `report_json.py`, `report_html.py` | machine and human reports (autoescaped, no scripts) | no |
| `cli.py` | commands and exit codes | all |
| `fakes.py` | in-memory DynamoDB and Lambda used by `demo` and the offline tests | no |

The engine depends on two small interfaces (`StateStore`, `Invoker`). The same code runs in Lambda, on a laptop and against fakes, which is why most behaviour can be tested offline.

## Design decisions

* **Compare against B, not only against I.** Old code often rewrites fields anyway; B shows what the old version does on original data.
* **Run the old version twice on I.** Disagreement means the old code is not repeatable (clock, randomness): that unit is INCONCLUSIVE.
* **Known-key consistent reads, never a Scan snapshot.** A Scan is used only to find stray items.
* **Fail closed.** Any unknown outcome (timeout, unknown invoke error) becomes INFRA/INCONCLUSIVE and is never retried; the runner waits out the function timeout before touching the table again.
* **No alias, no $LATEST, no traffic shifting.** Only published numeric versions, so the code that ran is known; `ExecutedVersion` must equal the qualifier.
