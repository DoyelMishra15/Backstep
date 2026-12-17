# Interview notes

**30-second pitch.** "Rollbacks restore old code, not old data. If the new version wrote an attribute the old version doesn't know about, a rollback can silently erase it. Backstep runs both real published Lambda versions against a scratch DynamoDB table and compares what the old version does to new data with what it does to original data, then reports typed per-attribute verdicts."

**Why compare against B?** Without the old-on-original run, you can't tell "old code always rewrites this field" from "old code destroyed what new code wrote".

**New in 0.3, good stories.** I audited my own v0.2 and found six real defects (a one-off item deletion reported as data loss; events able to name the lease key; timeout only warned about; resumed results not integrity-checked; a verify command that could wipe a table; duplicate async events), fixed each, and mutation-checked the tests. **New in 0.2.** Results are bound to versions, code hashes and inputs by a manifest, so a stale resume is refused. Two runs cannot share the scratch table (a lease item with conditional writes, renewed per step). Cleanup is proven, not assumed, and a dirty table can never produce a PASS. A policy test caught two missing IAM permissions before deployment.

**Hard problems I'd talk about.** missing vs null vs empty vs 0 vs false; exact decimal comparison; repeatability (B vs B'); no-effect tests that prove nothing; derived values (capped at review); timeouts and unknown invocation outcomes (never retried, quarantined); proving which code ran (`ExecutedVersion`); partial runs never reported as success.

**What I'd say about limits.** One old operation after one new write; events are hand-written; fakes are not AWS; I'd run `pytest -m aws` and show the report before claiming anything.

**Demo script (3 minutes).** 1) `backstep demo --pair unsafe`, open the report, walk one DROP card (I/B/B'/W/R). 2) `backstep demo --pair corrected`. 3) Show `app/v1/app.py` PutItem vs `app/v1p/app.py` UpdateItem. 4) If AWS is deployed: `backstep run --old 1 --new 3 --local` live. 5) Show LIMITATIONS.md.

**Be ready to explain** every module in `src/backstep/` and why `compare.py` has no I/O. This project was built with AI assistance (see AI_TOOLS.md); say so.

**New in 0.4.** Reviewing my own CLI I found it trusted `status.json` for a run id, so a run id that had finished before could make a runner that never started look like a fresh result. I fixed it with attempt ids and proved the property with tests that simulate that exact runner, plus tampering and concurrency cases. A second bug: my S3 verification swallowed a failed cleanup and still said PASS. Both fixes were mutation-checked, and two of my first tests did not catch their mutants, so I added tests until they did. Honest framing: all of it is offline/emulator evidence until `verify-aws` runs on a real account.
