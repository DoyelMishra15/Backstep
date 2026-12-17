# Demo script (about 3 minutes) and what is real

Record the screen while you run these. Say out loud which environment each result comes from; the report banner shows it.

| Time | Do | Say |
|---|---|---|
| 0:00 | Show the README one-line problem and `docs/LIMITATIONS.md` heading | "Rolling back code does not roll back data. Backstep checks what the old version does to data the new version wrote." |
| 0:20 | `backstep demo --pair unsafe`, open the HTML report | "Offline simulation, real engine, sample handlers. One DROP card: seed I, baselines B and B', new W, rollback R." |
| 1:00 | Show `app/v1/app.py` (PutItem rewrite) next to `app/v1p/app.py` (UpdateItem) | "The unsafe old version rewrites the whole item and drops the new attribute." |
| 1:20 | `backstep demo --pair corrected` | "No data loss; one REVIEW and two inconclusive are shown honestly, gate NEEDS_ACKNOWLEDGEMENT." |
| 1:50 | **Only if deployed:** `bash scripts/deploy.sh`, `backstep verify-aws --with-runner`, show `outcome: VERIFIED` and the evidence JSON | "This is a real account: published versions, ExecutedVersion, DynamoDB, runner, S3." |
| 2:30 | `backstep run --old 1 --new 3`, show `Attempt:` line in the output and the report's "Produced by attempt" | "The CLI only accepts the report its own attempt produced." |
| 2:50 | `bash scripts/teardown.sh` | "Everything removed, including all object versions; the shared SAM bucket is left unless asked." |

If you cannot run the AWS rows, skip them and say so on camera. A video of offline results must not be presented as an AWS demonstration.
