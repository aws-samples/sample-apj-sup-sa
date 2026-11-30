#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Delete what infra/deploy.sh created, from the sample folder, with the same credentials and AWS_REGION:
#
#   bash infra/destroy.sh
#
# Deletes the sample's stack (queue, Lambda router, AgentCore runtime, DynamoDB table, S3 bucket and its
# objects), then the Strands Decider endpoint stack. The CDK bootstrap stack is left in place.
#
# Options (environment variables):
#   KEEP_DECIDER=1   keep the Decider endpoint (for example, when other stacks use it)
#   CASCADE_STACK    name of the sample's stack (default event-driven-agent-cascade)
#   FORCE=1          do not ask for confirmation
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export AWS_REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-west-2}}"
export AWS_DEFAULT_REGION="$AWS_REGION"
CASCADE_STACK="${CASCADE_STACK:-event-driven-agent-cascade}"
DECIDER_STACK="strands-decider-2b-qwen3-5-v1-2610"   # the upstream stack is named after the endpoint
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "ERROR: .venv not found; run infra/deploy.sh or install the sample first" >&2; exit 1; }

STACKS=("$CASCADE_STACK")
[ "${KEEP_DECIDER:-0}" = "1" ] || STACKS+=("$DECIDER_STACK")

echo "This deletes these stacks in $AWS_REGION, and everything in them: ${STACKS[*]}"
if [ "${FORCE:-0}" != "1" ]; then
  read -r -p "Type yes to continue: " answer
  [ "$answer" = "yes" ] || { echo "Nothing deleted."; exit 0; }
fi

# Deletes one CloudFormation stack and waits; a stack that does not exist is skipped.
"$PY" - "${STACKS[@]}" <<'EOF'
import sys
from cascade import aws

cfn = aws.client("cloudformation")
for name in sys.argv[1:]:
    try:
        cfn.describe_stacks(StackName=name)
    except cfn.exceptions.ClientError:
        print(f"{name}: not found, skipped")
        continue
    print(f"{name}: deleting (a few minutes)...", flush=True)
    cfn.delete_stack(StackName=name)
    cfn.get_waiter("stack_delete_complete").wait(StackName=name, WaiterConfig={"Delay": 15, "MaxAttempts": 120})
    print(f"{name}: deleted")
EOF
