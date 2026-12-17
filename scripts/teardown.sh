#!/usr/bin/env bash
# Delete everything Backstep created, and say plainly what is left.
#
#   bash scripts/teardown.sh                              delete the stack and this project's files
#   bash scripts/teardown.sh --delete-sam-artifact-bucket also delete the SAM-managed artifact bucket (shared!)
#
# Two different buckets are involved:
#   * the RESULTS bucket belongs to this stack. It is emptied (every version) and deleted with the stack.
#   * the SAM ARTIFACT bucket (stack "aws-sam-cli-managed-default") is created by `sam deploy --resolve-s3`. It is
#     shared by every SAM project in this account and region and is NOT part of this stack, so deleting this stack
#     never deletes it. By default only this project's files (prefix "<stack>/") are removed from it. The bucket and
#     its stack stay unless you pass --delete-sam-artifact-bucket and type the bucket name.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib.sh
. scripts/lib.sh

delete_artifact_bucket=0
for arg in "$@"; do
  case "$arg" in
    --delete-sam-artifact-bucket) delete_artifact_bucket=1 ;;
    *) die "unknown option: $arg" ;;
  esac
done

require_tools
python3 -c "import backstep" 2>/dev/null || die "the backstep package is not installed here (run: pip install -e '.[dev]')"
require_account
confirm "Delete stack '$STACK_NAME' (table, results bucket and its contents, functions, roles)?"

MANAGED_STACK="aws-sam-cli-managed-default"
managed_bucket="$(aws cloudformation describe-stacks --stack-name "$MANAGED_STACK" --query "Stacks[0].Outputs[?OutputKey=='SourceBucket'].OutputValue" --output text 2>/dev/null || true)"

bucket="$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Outputs[?OutputKey=='ResultsBucket'].OutputValue" --output text 2>/dev/null || true)"
if [ -n "$bucket" ] && [ "$bucket" != "None" ]; then
  echo "emptying results bucket s3://$bucket (all versions)"
  python3 -m backstep.teardown empty "$bucket" --whole-bucket --region "$REGION"
fi
aws cloudformation delete-stack --stack-name "$STACK_NAME"
aws cloudformation wait stack-delete-complete --stack-name "$STACK_NAME"
rm -f .backstep-versions.json
echo "deleted stack $STACK_NAME"

if [ -n "$managed_bucket" ] && [ "$managed_bucket" != "None" ]; then
  echo "removing this project's deployment files from the shared SAM artifact bucket s3://$managed_bucket/$STACK_NAME/"
  python3 -m backstep.teardown empty "$managed_bucket" --prefix "$STACK_NAME/" --region "$REGION"
  if [ "$delete_artifact_bucket" = "1" ]; then
    echo "WARNING: s3://$managed_bucket is shared by every SAM project in $REGION; deleting it breaks their next 'sam deploy --resolve-s3' until it is recreated."
    read -r -p "Type the bucket name to delete it and its stack '$MANAGED_STACK': " typed
    [ "$typed" = "$managed_bucket" ] || die "bucket name did not match; the shared bucket was left in place"
    python3 -m backstep.teardown empty "$managed_bucket" --whole-bucket --region "$REGION"
    aws cloudformation delete-stack --stack-name "$MANAGED_STACK"
    aws cloudformation wait stack-delete-complete --stack-name "$MANAGED_STACK"
    echo "deleted the SAM artifact bucket stack $MANAGED_STACK"
  else
    echo "left in place: the shared SAM artifact bucket s3://$managed_bucket (stack $MANAGED_STACK). It costs almost nothing."
    echo "To remove it too: bash scripts/teardown.sh --delete-sam-artifact-bucket"
  fi
fi
echo "Not deleted by this script: CloudWatch log groups are part of the stack and are deleted with it; nothing else was created."
