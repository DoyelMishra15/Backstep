#!/usr/bin/env bash
# Optional: create a small monthly cost budget with an email alert. Usage: bash scripts/budget_alarm.sh you@example.com [usd]
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/lib.sh
. scripts/lib.sh
require_tools
require_account
email="${1:?usage: budget_alarm.sh EMAIL [USD_LIMIT]}"
limit="${2:-5}"
confirm "Create budget 'backstep-budget' of ${limit} USD per month with alerts to $email?"
aws budgets create-budget --account-id "$ACCOUNT_ID" \
  --budget "{\"BudgetName\":\"backstep-budget\",\"BudgetLimit\":{\"Amount\":\"$limit\",\"Unit\":\"USD\"},\"TimeUnit\":\"MONTHLY\",\"BudgetType\":\"COST\"}" \
  --notifications-with-subscribers "[{\"Notification\":{\"NotificationType\":\"ACTUAL\",\"ComparisonOperator\":\"GREATER_THAN\",\"Threshold\":80,\"ThresholdType\":\"PERCENTAGE\"},\"Subscribers\":[{\"SubscriptionType\":\"EMAIL\",\"Address\":\"$email\"}]}]"
echo "budget created"
