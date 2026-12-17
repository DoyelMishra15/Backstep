#!/usr/bin/env bash
# Build a reproducible Backstep submission bundle without AWS credentials or deployment.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

for tool in python3 pytest ruff mypy sam backstep; do
  command -v "$tool" >/dev/null 2>&1 || {
    echo "error: $tool is required. Install project dev dependencies and AWS SAM CLI first." >&2
    exit 1
  }
done

rm -rf dist
mkdir -p dist/build-logs

echo "== dependency consistency"
python3 -m pip check 2>&1 | tee dist/build-logs/pip-check.txt

echo "== lint and type checks"
ruff check src tests 2>&1 | tee dist/build-logs/ruff.txt
mypy --strict 2>&1 | tee dist/build-logs/mypy.txt

echo "== offline test suite"
pytest 2>&1 | tee dist/build-logs/pytest.txt

echo "== validate SAM template"
sam validate --lint 2>&1 | tee dist/build-logs/sam-validate.txt

echo "== build both Lambda packages (no AWS login required)"
mkdir -p app/current
cp app/v1/app.py app/current/app.py
sam build --template-file template.yaml --no-cached 2>&1 | tee dist/build-logs/sam-build.txt

test -f .aws-sam/build/TargetFunction/app.py || {
  echo "error: TargetFunction source is missing from the SAM build." >&2
  exit 1
}
test -f .aws-sam/build/RunnerFunction/backstep/runner.py || {
  echo "error: RunnerFunction source is missing from the SAM build." >&2
  exit 1
}

echo "== run both offline safety scenarios"
set +e
backstep demo --pair unsafe 2>&1 | tee dist/build-logs/demo-unsafe.txt
unsafe_status=${PIPESTATUS[0]}
backstep demo --pair corrected 2>&1 | tee dist/build-logs/demo-corrected.txt
corrected_status=${PIPESTATUS[0]}
set -e

if [ "$unsafe_status" -ne 1 ]; then
  echo "error: unsafe demo returned $unsafe_status; expected exit code 1." >&2
  exit 1
fi
if [ "$corrected_status" -ne 2 ]; then
  echo "error: corrected demo returned $corrected_status; expected exit code 2." >&2
  exit 1
fi

for report in reports/runs/offline-unsafe/report.html reports/runs/offline-corrected/report.html; do
  test -s "$report" || {
    echo "error: expected demo report not found: $report" >&2
    exit 1
  }
done

PACKAGE="dist/backstep-submission"
rm -rf "$PACKAGE"
mkdir -p "$PACKAGE"
cp README.md CHANGELOG.md pyproject.toml requirements-dev.txt template.yaml "$PACKAGE/"
cp -R src app cases tests docs scripts "$PACKAGE/"
cp -R .aws-sam/build "$PACKAGE/sam-build"
mkdir -p "$PACKAGE/reports" "$PACKAGE/build-logs"
cp -R reports/runs/offline-unsafe "$PACKAGE/reports/"
cp -R reports/runs/offline-corrected "$PACKAGE/reports/"
cp dist/build-logs/*.txt "$PACKAGE/build-logs/"

# Remove generated caches and bytecode from the submission bundle.
find "$PACKAGE" -type d \( -name '__pycache__' -o -name '.pytest_cache' -o -name '.mypy_cache' -o -name '.ruff_cache' \) -prune -exec rm -rf {} +
find "$PACKAGE" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

cat > "$PACKAGE/BUILD_MANIFEST.txt" <<'EOF'
Backstep offline build bundle

Includes:
- Project source, sample app versions, test cases, and tests
- AWS SAM template and successfully built TargetFunction/RunnerFunction artifacts
- Offline unsafe and corrected scenario HTML reports
- Build, validation, lint, type-check, and test logs

AWS deployment: NOT PERFORMED.
This bundle is designed to build and demonstrate Backstep without AWS credentials.
Offline simulation results are not evidence of live AWS behavior.
EOF

python3 - <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

source = Path("dist/backstep-submission")
archive = Path("dist/backstep-submission.zip")
with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
    for path in sorted(source.rglob("*")):
        if path.is_file():
            bundle.write(path, path.relative_to("dist"))

print(f"Created {archive} ({archive.stat().st_size:,} bytes)")
PY

echo
echo "Submission build complete."
echo "Bundle: dist/backstep-submission.zip"
echo "AWS credentials were not used; no cloud resources were created."
