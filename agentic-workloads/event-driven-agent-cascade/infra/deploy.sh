#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Deploy cloud mode in one command, from the sample folder:
#
#   export AWS_PROFILE=<your-profile> AWS_REGION=us-west-2     # or keys, or an instance role
#   bash infra/deploy.sh
#
# Steps (each is skipped when already done, so re-running is safe):
#   1. Python environment (.venv) with the sample's and the CDK app's requirements
#   2. Credentials and Region check
#   3. CDK bootstrap of the account and Region, if missing
#   4. Strands Decider SageMaker endpoint, from the upstream Strands Decider stack (reused if it exists)
#   5. Deployment packages (infra/build_packages.sh)
#   6. The sample's stack: SQS, Lambda router, AgentCore Runtime, DynamoDB, S3
#
# Options (environment variables):
#   DECIDER_INSTANCE      SageMaker instance for Decider (default ml.m5.2xlarge, CPU; ml.g6.xlarge for GPU)
#   DECIDER_FALLBACKS     instance types to try when the first has no capacity, e.g. ml.g5.xlarge
#   DECIDER_REDEPLOY=1    deploy the Decider stack even if the endpoint exists (to change its instance)
#   CASCADE_STACK         name of the sample's stack (default event-driven-agent-cascade)
#   CDK_REQUIRE_APPROVAL  "broadening" (default: CDK asks before creating IAM permissions) or "never"
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export AWS_REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-west-2}}"
export AWS_DEFAULT_REGION="$AWS_REGION"   # the CDK CLI and the sample's clients use the same Region
export CASCADE_STACK="${CASCADE_STACK:-event-driven-agent-cascade}"
DECIDER_MODEL="StrandsAgents/strands-decider-2B-qwen3.5-v1-2610"
DECIDER_ENDPOINT="strands-decider-2b-qwen3-5-v1-2610"   # the upstream stack names the endpoint after the model
DECIDER_INSTANCE="${DECIDER_INSTANCE:-ml.m5.2xlarge}"
DECIDER_FALLBACKS="${DECIDER_FALLBACKS:-}"
DECIDER_REPO_URL="https://github.com/strands-labs/strands-decider.git"
DECIDER_REF="6d85079caf1f1906ebb0f1370b56ef28ba7aa93e"   # the upstream commit this sample was tested with
DECIDER_DIR="$ROOT/infra/vendor/strands-decider"
APPROVAL="${CDK_REQUIRE_APPROVAL:-broadening}"
PY="$ROOT/.venv/bin/python"

step() { printf '\n==> %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }
need() { command -v "$1" >/dev/null 2>&1 || fail "$1 not found: $2"; }

need node "install Node.js 22 or later (https://nodejs.org)"
need npx "install Node.js 22 or later (https://nodejs.org)"
need uv "install uv (https://docs.astral.sh/uv/)"
need git "install git"
node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)' \
  || fail "Node.js $(node --version) is too old; install Node.js 22 or later"

step "1/6 Python environment (.venv)"
[ -x "$PY" ] || uv venv --quiet -p 3.12 "$ROOT/.venv"
uv pip install --quiet --python "$PY" -r requirements.txt -r requirements-infra.txt

step "2/6 Credentials and Region"
ACCOUNT="$("$PY" -c 'from cascade import aws; print(aws.client("sts").get_caller_identity()["Account"])' 2>/dev/null)" \
  || fail "no usable AWS credentials. Set AWS_PROFILE (run 'aws sso login' first for SSO), or
       AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN, then run this script again."
echo "Account $ACCOUNT, Region $AWS_REGION"

# Prints the CloudFormation stack's status, or NONE if it does not exist.
stack_status() {
  "$PY" - "$1" <<'EOF'
import sys
from cascade import aws
try:
    print(aws.client("cloudformation").describe_stacks(StackName=sys.argv[1])["Stacks"][0]["StackStatus"])
except Exception:
    print("NONE")
EOF
}

step "3/6 CDK bootstrap"
if [ "$(stack_status CDKToolkit)" = "NONE" ]; then
  npx -y aws-cdk@2 bootstrap "aws://$ACCOUNT/$AWS_REGION"
else
  echo "Already bootstrapped"
fi

step "4/6 Strands Decider endpoint ($DECIDER_ENDPOINT)"
ENDPOINT_STATE="$("$PY" - "$DECIDER_ENDPOINT" <<'EOF'
import sys
from cascade import aws
sm = aws.client("sagemaker")
try:
    ep = sm.describe_endpoint(EndpointName=sys.argv[1])
except Exception:
    print("NONE"); sys.exit()
# The instance it runs on: with fallbacks (instance pools) that can be any of the listed types.
variant = (ep.get("ProductionVariants") or [{}])[0]
running = [p["InstanceType"] for p in variant.get("InstancePools", []) if p.get("CurrentInstanceCount")]
if not running:
    config = sm.describe_endpoint_config(EndpointConfigName=ep["EndpointConfigName"])["ProductionVariants"][0]
    running = [config.get("InstanceType") or "unknown instance"]
print(ep["EndpointStatus"], "on " + ", ".join(running))
EOF
)"
if [ "${ENDPOINT_STATE%% *}" = "InService" ] && [ "${DECIDER_REDEPLOY:-0}" != "1" ]; then
  echo "Reusing the existing endpoint (${ENDPOINT_STATE#* }). Set DECIDER_REDEPLOY=1 to change its instance."
else
  [ "$ENDPOINT_STATE" = "NONE" ] || [ "${ENDPOINT_STATE%% *}" = "InService" ] || [ "${ENDPOINT_STATE%% *}" = "Failed" ] \
    || fail "the endpoint is ${ENDPOINT_STATE%% *}; wait until it is InService and run this script again"
  if [ ! -d "$DECIDER_DIR/.git" ]; then
    git init --quiet "$DECIDER_DIR"
    git -C "$DECIDER_DIR" remote add origin "$DECIDER_REPO_URL"
  fi
  git -C "$DECIDER_DIR" fetch --quiet --depth 1 origin "$DECIDER_REF"
  git -C "$DECIDER_DIR" checkout --quiet --force FETCH_HEAD
  (
    cd "$DECIDER_DIR/deploy/sagemaker"
    npm ci --silent --no-audit --no-fund
    echo "Deploying on $DECIDER_INSTANCE (a new endpoint takes 10 to 30 minutes; CPU instances also build an image)"
    npx cdk deploy --require-approval "$APPROVAL" -c model="$DECIDER_MODEL" -c instance_type="$DECIDER_INSTANCE" \
      ${DECIDER_FALLBACKS:+-c fallback_instance_types="$DECIDER_FALLBACKS"}
  )
fi

step "5/6 Deployment packages"
bash "$ROOT/infra/build_packages.sh"

step "6/6 Stack $CASCADE_STACK"
(cd "$ROOT/infra" && npx -y aws-cdk@2 deploy "$CASCADE_STACK" --require-approval "$APPROVAL" \
  -c decider_endpoint="$DECIDER_ENDPOINT")

cat <<EOF

Done. Cloud mode is deployed in $AWS_REGION. Next, from this folder:
  .venv/bin/python eval/compare.py --target cloud --runs 1      # or the notebook with MODE = "cloud"
When you are done (the Decider endpoint bills by the hour, even when idle):
  bash infra/destroy.sh
EOF
