# Critical self-assessment (v0.5.0)

The official judging rubric is not available in this project's context, so the five dimensions are generic (AWS usage, idea and impact, execution, demo, design and usability). Marks are **estimates out of 6 each, not predictions of any judge's score**. They are capped by one fact: **no check has ever run against real AWS.** 30/30 is not supportable.

| Dimension | Est. /6 | Evidence | Cap and weaknesses |
|---|---|---|---|
| AWS usage | 3 | Minimal service set (Lambda versions, DynamoDB, S3, IAM, Logs, SAM); policy test; `verify-aws` with attempt-bound runner check, ready to run | Zero live evidence. IAM, Lambda semantics, throttling, version retention are assumed. Cannot exceed ~3 until `backstep verify-aws --with-runner` returns `VERIFIED` on a real account. |
| Idea and impact | 4 | Real problem, precise mechanism, honest scope (`docs/PRIOR_ART.md`) | Value shown only on a synthetic service; no real-world case study; no measured error rate. |
| Execution | 5 | 569 offline tests (fakes + moto), 7 audited defects fixed over v0.3/v0.4, each fix mutation-checked, engine mutation score 97.6% (484/496), independent oracle, strict types, lint, SAM validate/build | Three successive audits each found real bugs, so more probably remain. Cases and expectations are written by the engine's author. The runner Lambda has never executed. Mutation score and oracle measure test strength, not rule correctness. |
| Demo | 2 | Offline `backstep demo`; `docs/DEMO.md` shot list that says which rows need a real account | No video and no recorded live run. |
| Design/usability | 5 | JSON/exit-code CLI, preflight, `--accept-existing`, attempt id in output and report, environment banner, integrity section, safer teardown | Automated axe audit only (no screen reader); operator IAM policy provided but never evaluated by AWS; cases are hand-written JSON; no usability test with another person. |

**Total (estimate): 19/30** (design/usability 4 → 5 for the audited and fixed responsive report and a least-privilege operator policy; the other rows are unchanged). v0.5 strengthened the evidence for existing claims; it added no live evidence. **25/30 is not reachable from offline work**: it needs a real `verify-aws` run and a recorded demo.

## Not claimed
* AWS verification of any kind; real DynamoDB concurrency; IAM correctness; Lambda timing and throttling behaviour.
* A false-positive or false-negative rate.
* That more defects do not exist.

## Fastest route to a higher honest score
1. Deploy; run `backstep verify-aws --with-runner` and `pytest -m aws`; commit the evidence JSON; fill `docs/RESULTS.md`; fix whatever breaks.
2. Record the live run following `docs/DEMO.md`.
3. Add one real-world case study and have someone else write five cases.
