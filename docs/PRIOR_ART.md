# Prior art and what is different

Checked by web search during design; descriptions are summaries, not endorsements. Verify before citing.

* **Rollback guidance and deployment tools** (AWS Lambda versions/aliases, CodeDeploy hooks, SAM) roll code back; they do not check what the older code does to newer data.
* **Persistence-layer save modes** (for example DynamoDBMapper's UPDATE vs CLOBBER) are the known mechanism behind many dropped-attribute bugs. Backstep finds the *effect* regardless of mechanism.
* **Upgrade/downgrade failure research** (DUPTester, DUPChecker, UpFuzz and related work on distributed systems) studies data-format incompatibility across versions, mostly for upgrades of long-lived systems. Backstep is a small, practical, serverless-specific counterfactual check.
* **Property-based testing** (Hypothesis) and **differential testing** (Diffy-style comparison of two versions on the same input) inspired the B/B' repeatability check and the property tests.
* Tools in adjacent space found during research (Backread, Rolloutproof, ControVol, SchemaProof, Flux) overlap in goals to varying degrees; this project does not claim novelty over them. Its contribution is the specific combination: run both real published Lambda versions on a scratch table, compare old-on-new against old-on-original per attribute, and report typed, reproducible verdicts.
