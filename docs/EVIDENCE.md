# Evidence map

Every capability claimed in this project, the test that backs it, and the strongest tier of evidence that exists today.

Tiers: **F** = hand-written in-memory fakes, **E** = moto AWS emulator (real boto3 request paths, conformant conditional writes, no Lambda service), **A** = real AWS (`backstep verify-aws` or `pytest -m aws`). **No A-tier evidence exists yet.** A claim marked "F/E" is not verified on AWS.

| # | Capability | Test(s) | Tier today |
|---|---|---|---|
| 1 | Resume bound to old/new version number, code hash, config fingerprint, case inputs, declarations, settings, engine version, run id | `tests/unit/test_manifest_resume.py::test_manifest_changes_with_every_bound_input`, `::test_manifest_changes_with_engine_version` | F/E |
| 2 | Cosmetic edits (title, description, acknowledgements) do not invalidate results | `::test_manifest_ignores_what_cannot_change_results` | F/E |
| 3 | Stale resume refused, nothing invoked, existing files byte-identical, table untouched, lease released | `::test_resume_with_anything_changed_is_rejected_and_results_untouched` (5 variants) | F/E |
| 4 | Orphan, tampered or corrupt stored results rejected | `::test_case_results_without_a_manifest_are_not_trusted`, `::test_tampered_case_file_is_rejected`, `::test_corrupt_manifest_is_rejected` | F/E |
| 5 | Crash mid-run, then resume gives the same verdicts as an uninterrupted run | `::test_crash_mid_run_then_resume_gives_the_same_result_as_an_uninterrupted_run` | F/E |
| 6 | Table proven empty after every case | `tests/unit/test_cleanup.py::test_a_successful_run_proves_the_table_is_empty`; matrix asserts table and lease item empty | F/E |
| 7 | Dirty table at start refused; foreign data never deleted | `::test_table_must_be_clean_before_a_run_starts` | F/E |
| 8 | Too many strays or a failed delete → `CLEANUP_FAILED`, run stops, gate never PASS, lease released | `::test_too_many_stray_items_fail_closed_and_stop_the_run`, `::test_failed_delete_fails_closed_and_a_clean_looking_case_is_not_a_pass` | F/E |
| 9 | Two runs cannot overlap (forced overlap; 5-round race) | `tests/unit/test_isolation.py::test_overlap_is_forced_second_run_is_refused_and_first_finishes_unharmed`, `::test_two_simultaneous_runs_cannot_both_use_the_table` | F/E |
| 10 | Lease semantics: expiry plus skew, renewal, stale owner cannot delete the new owner's lease | `::test_takeover_only_after_expiry_plus_skew`, `::test_renew_extends_the_lease`, `::test_second_run_is_refused_while_the_first_holds_the_lease` | E |
| 11 | Run that loses the lease stops, no further invocations, other owner's data untouched, no report published | `::test_a_run_that_loses_the_lease_stops_and_leaves_the_other_runs_data_alone` | F/E |
| 12 | `reset-table` refuses while a live lease exists | `::test_wipe_refuses_a_live_lease_unless_forced` | E |
| 13 | Duplicate async delivery does not re-run; differing event for existing run rejected without overwriting status | `tests/offline/test_runner_handler.py::test_duplicate_delivery_of_the_same_event_does_not_run_anything_twice`, `::test_event_with_different_versions_for_an_existing_run_is_rejected_and_results_kept` | E (Lambda faked) |
| 14 | Event cannot redirect table or function; bad versions/ids refused before any table access | `::test_event_cannot_redirect_the_table_or_function`, `::test_bad_events_are_refused_before_touching_the_table` | E |
| 15 | 15 cases × 2 version pairs match hand-written verdicts, causes, findings, excluded paths and B/B′/W/R states | `tests/offline/test_matrix.py` (fake and moto backends) | F/E |
| 16 | Every DynamoDB type round-trips (S, N incl. 38 digits, BOOL, NULL, M, L, SS, NS, B, BS, empty string/list/map) | `tests/offline/test_types_and_false_positives.py::test_every_dynamodb_type_survives_the_state_store_round_trip` | F/E |
| 17 | Real type changes detected: number→string, bool→number, ""→null, null/zero removed, list reorder, byte change, set member lost, big-number off by one, nested drop/revert | same file, `test_real_type_changes_are_detected`, `test_nested_*` | F/E |
| 18 | False-positive guards: representation-only changes, read-only old, lossless rewrite, intentional delete, identical-code rollback (10 write kinds), both-changed counter → review not loss | same file | F/E |
| 19 | 20 identical runs per pair (6 on the emulator); HTML deterministic | `tests/offline/test_repeatability.py` | F/E (A: `pytest -m aws`) |
| 20 | Rule table for classification, gate, case schema, typed equality | `tests/unit/test_compare_rules.py`, `test_gate_and_cases.py`, `test_typed.py`; hypothesis in `tests/property/` | pure logic |
| 21 | Invocation by numeric qualifier only; `ExecutedVersion` must match; throttle retried once, other errors never; timeout = unknown outcome | `tests/unit/test_aws_layer.py` | F (stubbed Lambda client) |
| 22 | Runner IAM covers every API the runner code calls; no wildcards; target is item-operations only; bucket private and expiring | `tests/unit/test_template_policy.py` (mutation-checked: removing `UpdateItem` fails it) | static |
| 23 | Report escapes hostile values, contains no script, labels non-AWS environments | `tests/unit/test_runner_report_cli.py` | F/E |
| 24 | `verify-aws` logic passes on a healthy emulator and fails on wrong ExecutedVersion, untagged table | `tests/offline/test_verify_emulator.py` | E |
| 25 | Published versions exist, differ, are invoked explicitly, `ExecutedVersion` matches on real Lambda | `backstep verify-aws` checks `published_versions`, `explicit_invocation` | **not run (A)** |
| 26 | Real DynamoDB operations, types, lease contention | `verify-aws` checks `dynamodb_types`, `lease` | **not run (A)** |
| 27 | S3 reports written with encryption; public access block present | `verify-aws` check `s3_reports` | **not run (A)** |
| 28 | Runner Lambda end to end | `verify-aws --with-runner` | **not run (A)** |

## v0.3 additions (tier F/E, offline)
| # | Claim | Test | Tier |
|---|---|---|---|
| 29 | A whole-item finding not reproduced by the repeat run is INCONCLUSIVE; a reproduced one stays | `test_hardening_v03.py` section 1 (unit + end-to-end, both backends) | F, E |
| 30 | Cases cannot name the reserved namespace; the store refuses reserved keys; lease tampering stops the run | section 2 | F, E |
| 31 | Over-long function timeouts are refused; no case starts without worst-case time left | section 3 | F, E |
| 32 | Altered, unbound, unclean or unreadable stored results are not reused; finished runs are verified before being returned | section 4 | F, E |
| 33 | Duplicate deliveries are no-ops and never disturb a running run | section 5, `test_runner_handler.py` | F, E |
| 34 | `verify-aws` refuses a non-empty table, yields to a live lease, never reports emulator or partial evidence as verified | `test_verify_emulator.py` (v0.3 block) | E |

## v0.4 additions (tier F/E, offline)
| # | Claim | Test | Tier |
|---|---|---|---|
| 35 | A runner that never starts, or an earlier attempt's COMPLETE/FAILED status, cannot be returned as the current result | `test_attempts_v04.py` (stale-results section) | E |
| 36 | Reports from another attempt, a replaced report, or one bound to other versions are rejected; non-executing states never yield a report | same file (tampering section) | E |
| 37 | Attempt ids are validated; concurrent attempts leave the running one undisturbed; same-attempt redelivery is idempotent; a bad attempt never overwrites a finished run's status; partial runs resume and credit both attempts | same file (security, concurrency, recovery) | E |
| 38 | A probe object that cannot be removed or whose removal is unproven makes the S3 check FAIL (unversioned and versioned buckets) and the outcome never VERIFIED | `test_s3_cleanup_v04.py` | E |
| 39 | Teardown removes every object version and delete marker, verifies emptiness, refuses a whole-bucket empty without a flag; script text names both buckets and uses the safe default | `test_s3_cleanup_v04.py` | E |

Mutation checks done for the v0.3 and v0.4 fixes: each fix was reverted in turn and its tests failed (the first attempt-record check mutants survived and led to two more tests). There is no mutation testing of the comparison rules themselves.

| 40 | Decision logic is pinned by tests | `tools/mutation_check.py`; `docs/evidence/mutation_pass*.json` (484/496 killed) | F |
| 41 | Engine agrees with an independent oracle | `tests/offline/test_oracle.py` | F |
| 42 | Report has no axe violations and no phone-width overflow | `tools/a11y_audit.py`, `tests/offline/test_report_layout.py` | local Chromium |
| 43 | Operator policy covers the calls made | `tests/unit/test_operator_policy.py` | text only |

## What the offline suite cannot show
Lambda behaviour (the Lambda service is a fake), IAM evaluation, throttling, eventual consistency, version retention, reserved concurrency limits, clock behaviour across machines, CloudWatch. The IAM test checks that policy text covers the calls in the code; it does not evaluate IAM.

## Bugs found by this process (kept as evidence the tests have teeth)
* Runner policy lacked `dynamodb:UpdateItem` once the lease was added, and `s3:ListBucket` (missing key would have been a 403): caught by the template-policy test.
* Cleanup in 0.1.0 left seed items in the table; local output path was printed wrongly: found while writing the cleanup tests.
* moto 5.0.28 lacked `ListTagsOfResource`; 5.1+ is required (pinned in `pyproject.toml`).
