#!/usr/bin/env bash
# Deploy the sample app three times (v1, v1p, v2) and publish a numbered version after each.
# Result: published versions 1 (v1, unsafe old), 2 (v1p, corrected old), 3 (v2, new).
# Usage: bash scripts/deploy.sh        (set BACKSTEP_YES=1 to skip the confirmation)
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib.sh
. scripts/lib.sh

require_tools
require_account
echo "This creates a small stack: one DynamoDB scratch table, one S3 bucket, two Lambda functions, two IAM roles."
echo "Everything is deleted by: bash scripts/teardown.sh"
confirm "Deploy stack '$STACK_NAME'?"

if aws cloudformation describe-stacks --stack-name "$STACK_NAME" >/dev/null 2>&1; then
  # shellcheck disable=SC2016
  existing="$(aws lambda list-versions-by-function --function-name "${STACK_NAME}-target" --query 'length(Versions[?Version!=`$LATEST`])' --output text 2>/dev/null || echo 0)"
  if [ "$existing" != "0" ]; then
    die "stack '$STACK_NAME' already has $existing published version(s). Run scripts/teardown.sh first so the versions are numbered 1, 2, 3."
  fi
fi

reserved=1
deploy_variant() {
  local label="$1"
  echo "== deploying variant $label"
  rm -rf app/current && mkdir -p app/current && cp "app/$label/app.py" app/current/app.py
  sam build --template-file template.yaml >/dev/null || return 1
  sam deploy --stack-name "$STACK_NAME" --region "$REGION" --resolve-s3 --s3-prefix "$STACK_NAME" --capabilities CAPABILITY_IAM \
    --no-confirm-changeset --no-fail-on-empty-changeset \
    --parameter-overrides "AppLabel=$label" "TargetReservedConcurrency=$reserved" \
    --tags "backstep-stack=$STACK_NAME" >/dev/null || return 1
  aws lambda publish-version --function-name "${STACK_NAME}-target" --description "sample app $label" \
    --query Version --output text
}

if ! sam_out="$(deploy_variant v1 2>&1)"; then
  if echo "$sam_out" | grep -qi "unreservedconcurrent\|ReservedConcurrentExecutions"; then
    echo "Reserved concurrency was refused (new accounts often have a low limit). Retrying without it."
    reserved=0
    sam_out="$(deploy_variant v1)"
  else
    echo "$sam_out" >&2
    die "deploy failed"
  fi
fi
v1="$(echo "$sam_out" | tail -n1)"
v1p="$(deploy_variant v1p | tail -n1)"
v2="$(deploy_variant v2 | tail -n1)"
rm -rf app/current

printf '{"stack": "%s", "region": "%s", "unsafe_old": "%s", "corrected_old": "%s", "new": "%s", "reserved_concurrency": %s}\n' \
  "$STACK_NAME" "$REGION" "$v1" "$v1p" "$v2" "$([ "$reserved" = 1 ] && echo true || echo false)" > .backstep-versions.json
cat .backstep-versions.json
echo
echo "Verify everything end to end:  backstep verify-aws --with-runner"
echo "Try:  backstep run --old $v1  --new $v2 --local     (expected: FAIL)"
echo "      backstep run --old $v1p --new $v2 --local     (expected: needs acknowledgement)"
