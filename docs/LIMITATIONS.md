# Limitations

Read these before relying on a result.

1. **Not proof of safety.** One old operation after one new write, for the cases you wrote. Untested events, longer histories and interleavings are not covered.
2. **You write the events.** Backstep cannot discover which operations matter.
3. **Intent is unknowable.** Derived values and both-changed values need a human (REVIEW_REQUIRED).
4. **Invisible when W = I.** If the new write equals the seed, nothing is detectable; the case is INCONCLUSIVE.
5. **Lists and sets are whole values**, so a lost list element is reported on the list, not the element.
6. **No concurrency, streams, TTL, multi-table transactions or external side effects.**
7. **Warm environments.** A handler that caches state between invocations can distort results.
8. **One key schema** (string `pk` hash key, no sort key) in this MVP.
9. **Small self-written case set.** 15 cases cannot support a false-positive or false-negative rate. They show the checker does what its rules say on known patterns.
10. **Offline ≠ AWS.** The fake DynamoDB implements only the subset of semantics the samples use. Real behaviour (throttling, version retention, IAM, reserved concurrency limits on new accounts, TransactGetItems permission) is unverified until `pytest -m aws` is run and recorded.
11. **Not wired to CodeDeploy.** A pre-traffic hook is a possible extension; the hook contract was read in documentation, not exercised.
12. **Lease timing.** Wall-clock based, 120 s lease plus 30 s skew tolerance. A crashed runner blocks the table for up to about 2.5 minutes. Two machines with clocks more than 30 s apart could break the exclusion; the lease is renewed before each step, so the practical window is small but not zero.
13. **A run that loses the lease cannot clean up** (the table is no longer its to touch), so the next run may find leftovers and refuse until `backstep reset-table`.
14. **Emulator is not AWS.** moto validates request shapes, condition expressions and serialization on a conformant emulator, but not throttling, IAM, KMS, version retention or the Lambda service. Lambda is a fake service in all offline tests.
15. **Nested paths** are resolved only when the map exists in the seed and in every state; otherwise the whole map is one unit (tested).
16. **S3 conditional writes are not used.** Mutual exclusion comes from the table lease, not S3, so two starters of the same run id are serialised by the lease and the manifest check, not by an S3 precondition.
17. **Attempt records and digests are not signatures.** They detect stale, mixed-up or accidentally changed results. Someone who can write to the results bucket can forge a record, a report and its digest together. Protect the bucket (IAM, S3 Object Lock) if that threat matters.
18. **Attempt ids prevent re-execution of the same delivery, not of a deliberate new start.** A person who starts the same run id again with a new attempt id on a PARTIAL or CLEANUP_FAILED run gets a resume, by design.
19. **The runner cannot tell a crashed attempt from a slow one.** The CLI reports "no progress" after the lease window; the attempt record stays STARTED. Recovery is manual (`backstep reset-table`, new run id).
20. **Probe objects left by `verify-aws`.** If cleanup fails the check fails and names the key; the bucket's 7-day lifecycle rule expires leftovers, and teardown removes them.
21. **The SAM artifact bucket outlives the stack unless you ask.** It is shared, so teardown removes only this project's prefix by default. Deployments made before v0.4 uploaded to the bucket root; those files are not removed by the default teardown.
22. **Mutation score is not correctness.** 484/496 mutants of the decision logic are killed; 12 survive (judged mostly equivalent, unproven). Tests and oracle were written by the engine's author, so shared misunderstandings of the rules would not be caught.
23. **`docs/OPERATOR_POLICY.json` is unevaluated.** A test checks it covers the actions the code calls; AWS has never evaluated it. Placeholders (REGION, ACCOUNT_ID, STACK_NAME, SCRATCH_TABLE, RESULTS_BUCKET) must be replaced.
24. **Accessibility is automated-only** (axe-core): no screen-reader or keyboard-user testing.
