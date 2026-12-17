#!/usr/bin/env bash
# Shared checks for Backstep scripts. Source this file; do not run it.
set -euo pipefail

STACK_NAME="${BACKSTEP_STACK:-backstep}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"

die() { echo "error: $*" >&2; exit 1; }

require_tools() {
  local tool
  for tool in aws sam python3; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed"
  done
}

require_account() {
  [ -n "$REGION" ] || die "set AWS_REGION (for example: export AWS_REGION=us-east-1)"
  export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
  ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text 2>/dev/null)" \
    || die "AWS credentials do not work. Run: aws configure   (or set AWS_PROFILE)"
  local key="${AWS_ACCESS_KEY_ID:-}"
  if [[ "$key" == AKIA* ]]; then
    echo "warning: you are using long-lived access keys (AKIA...). Prefer short-lived credentials where you can."
  fi
  echo "Account: $ACCOUNT_ID   Region: $REGION   Stack: $STACK_NAME"
}

confirm() {
  [ "${BACKSTEP_YES:-}" = "1" ] && return 0
  local answer
  read -r -p "$1 [y/N] " answer
  [ "$answer" = "y" ] || die "cancelled"
}
