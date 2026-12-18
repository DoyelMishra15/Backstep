# Backstep

[![Backstep CI](https://github.com/DoyelMishra15/Backstep/actions/workflows/ci.yml/badge.svg)](https://github.com/DoyelMishra15/Backstep/actions/workflows/ci.yml)

**Know what your rollback could destroy before it happens.**

Backstep checks whether rolling an AWS Lambda function back to an older published version would erase, revert or corrupt data that the newer version wrote to DynamoDB. It runs both real published versions against a scratch table and compares what the old version does to *new* data with what it does to *original* data.

> Status: v0.5.0. The offline build reports **569 passed, 92 skipped, 12 deselected** on Python 3.12. A separate Floci AWS-emulator integration run passed **13/13 verification checks**, including published Lambda version invocation, DynamoDB operations, S3 reports and runner Lambda execution. The recorded outcome is `EMULATOR_ONLY`; **real-AWS verification has not been run.** See [Floci evidence](docs/evidence/floci-2026-12-18.json) and [detailed results](docs/RESULTS.md).

## The idea in one picture

```
I   original data in the scratch table
B   old version run on I           (run twice: B and B'; if they differ, the old code is not repeatable)
W   new version run on I           (what the new version writes)
R   old version run on W           (what a rollback would do to the new data)
```

For every attribute, Backstep compares I, B, B', W and R and gives a verdict: `PRESERVED`, `POTENTIAL_DROP`, `POTENTIAL_REVERT`, `POTENTIAL_OVERWRITE`, `REVIEW_REQUIRED`, `INCONCLUSIVE` or `ROLLBACK_CRASH`. Comparing against B is what separates "the old version always rewrites this field" from "the old version destroyed what the new version wrote".

## Try it in 30 seconds (offline, no AWS)

```bash
pip install -e '.[dev]'
backstep demo --pair unsafe      # real engine + real sample handlers, in-memory fakes. Exit code 1 (FAIL)
backstep demo --pair corrected   # exit code 2 (needs acknowledgement: 1 review, 2 inconclusive)
# HTML reports: reports/runs/offline-unsafe/report.html and reports/runs/offline-corrected/report.html
pytest  # rerun the offline test suite
```

The demo is labelled OFFLINE SIMULATION in its output and report. It is not evidence about DynamoDB or Lambda.

## Automated CI

GitHub Actions runs `.github/workflows/ci.yml` on pushes to `main`, pull requests targeting `main`, and manual dispatches.

The workflow installs Python 3.12 and the development dependencies, then runs the reproducible build script. This includes dependency checks, Ruff, strict mypy, the offline test suite, SAM template validation, both Lambda package builds, and both safety demonstrations.

Successful runs upload `backstep-submission.zip` and build logs as downloadable artifacts retained for 14 days. The workflow requires no AWS credentials and does not deploy cloud resources.

## Run it on real AWS (GitHub Codespaces or any shell)

Use a dedicated sandbox AWS account or at least a dedicated region. The stack is small and costs cents; delete it afterwards.

```bash
pip install -e '.[dev]' aws-sam-cli
aws configure                       # or export AWS_PROFILE=...
export AWS_REGION=us-east-1
bash scripts/budget_alarm.sh you@example.com 5     # optional
bash scripts/deploy.sh                             # stack + versions 1 (unsafe old), 2 (corrected old), 3 (new)

backstep versions
backstep preflight --old 1 --new 3                # verify versions, table, inputs; runs nothing
backstep run --old 1 --new 3 --local               # expect FAIL: 8 cases with loss findings (10 findings) and 1 crash
backstep run --old 2 --new 3 --local               # expect NEEDS_ACKNOWLEDGEMENT, no loss
backstep run --old 1 --new 3                       # same check inside the runner Lambda, results via S3

backstep verify-aws --with-runner                  # end-to-end checks; writes reports/aws-evidence-*.json (the real-AWS evidence)
pytest -m aws                                      # the same checks as tests, plus 20-run repeatability
bash scripts/teardown.sh                           # delete the stack, empty every bucket version; the shared SAM artifact bucket is kept
                                                    # (add --delete-sam-artifact-bucket to remove it too; it is shared by all SAM projects)
```

`deploy.sh` publishes three versions of one function from `app/v1`, `app/v1p` and `app/v2`, so version numbers are 1, 2, 3 on a fresh stack. It refuses to run if versions already exist.

## Use it on your own function

1. Deploy your function so it writes **only** to a scratch table (the stack's table is tagged `backstep-scratch=true`; the runner refuses any table without the tag, with the wrong ARN, with a different key schema, or with more than 200 items).
2. Write cases in `cases/<yours>/*.json`: seed items, the event the new version handles, the event the old version will handle after rollback, and declarations (volatile and derived paths, each with a reason). See `cases/orders/` and `docs/ALGORITHM.md`.
3. Both versions must read `TABLE_NAME` from their environment. Run `backstep run --old N --new M --cases your/cases`.

Current scope: one DynamoDB table with a string `pk` hash key, Python or any runtime (Backstep only invokes), synthetic data, one old operation after one new write.

## Safety properties (each is tested; see `docs/EVIDENCE.md`)

* **Bound results.** `runs/<id>/manifest.json` binds a run to the old and new version numbers, code SHA-256 and configuration fingerprints, every case's inputs, the settings and the engine version. Resuming under the same run id with anything changed is refused (`StaleRunError`) and existing results are left untouched.
* **One run per table.** A lease item in the scratch table (conditional write, renewed before every step) means two runs cannot overlap. A run that loses the lease stops and touches nothing.
* **Verified cleanup.** The table must be clean at the start and is proven empty after every case. Otherwise the run stops as `CLEANUP_FAILED` and the gate is never PASS.
* **Duplicate delivery safe.** The same event delivered twice resumes from stored results and invokes nothing.

## Verdicts and exit codes

| Verdict | Meaning |
|---|---|
| PRESERVED | value survived, or old version treats it as it normally does |
| POTENTIAL_DROP / REVERT / OVERWRITE | the new version's value is gone / back to original / replaced |
| REVIEW_REQUIRED | a difference exists that cannot be attributed to loss (derived or both-changed values) |
| INCONCLUSIVE | evidence cannot support a verdict (no-effect event, unstable baseline, infra error). Never evidence of safety |
| ROLLBACK_CRASH | old version fails on new data but works on original data |

Exit codes: 0 pass, 1 fail, 2 needs acknowledgement, 3 error/partial/incomplete/stale/cleanup-failed. `--json` prints a machine-readable summary. Loss and crash cannot be acknowledged. Review and inconclusive can, with a recorded reason, in the case file.

## Layout

```
src/backstep/   typed values, comparison, gate, cases, state store, lease (lock), manifest, invoker, preflight, experiment, runner, verify, reports, CLI, fakes
app/            three versions of a sample order service (v1 unsafe old, v1p corrected old, v2 new)
cases/orders/   15 cases with hand-written expected states (generated by scripts/build_cases.py)
template.yaml   SAM stack: scratch table, results bucket, target function, runner function, scoped IAM
scripts/        deploy, teardown, budget alarm, case builder
tests/          unit, property, offline matrix, integration (aws marker)
docs/           architecture, algorithm, security, limitations, results, prior art, AI tools, interview notes
```

## Docs
`docs/ARCHITECTURE.md` · `docs/ALGORITHM.md` · `docs/SECURITY.md` · `docs/LIMITATIONS.md` · `docs/EVIDENCE.md` · `docs/RESULTS.md` · `docs/SCORECARD.md` · `docs/PRIOR_ART.md` · `docs/AI_TOOLS.md` · `docs/INTERVIEW.md` · `CHANGELOG.md`
