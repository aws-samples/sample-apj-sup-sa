#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Build the two deployment packages (Linux arm64 wheels, no Docker needed) and the reference data:
#   infra/build/agentcore.zip   Claude escalation agent for AgentCore Runtime (entry point main.py)
#   infra/build/router.zip      Lambda router (handler cloud.lambda_router.handler)
#   infra/build/reference/ap.json  seeded once into S3
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BUILD="$ROOT/infra/build"
rm -rf "$BUILD" && mkdir -p "$BUILD/agentcore" "$BUILD/router" "$BUILD/reference"
PIP=(uv pip install --python-platform aarch64-manylinux2014 --python-version 3.12 --only-binary=:all: --quiet)

# Same exact pins as requirements.txt, so local and cloud run the same versions.
"${PIP[@]}" --target "$BUILD/agentcore" -r "$ROOT/requirements.txt"
grep -E '^(boto3|httpx|pyyaml)==' "$ROOT/requirements.txt" > "$BUILD/router-requirements.txt"   # the router needs only these
"${PIP[@]}" --target "$BUILD/router" -r "$BUILD/router-requirements.txt"

copy_code() {
  local dest="$1"
  mkdir -p "$dest/accounts_payable" "$dest/cascade" "$dest/cloud"
  cp "$ROOT"/accounts_payable/{__init__,ap_system,ap_system_dynamodb,claude_tools,claude_agent}.py "$dest/accounts_payable/"
  cp "$ROOT"/cascade/*.py "$ROOT"/cascade/routing_policy.yaml "$dest/cascade/"
  cp "$ROOT"/cloud/__init__.py "$ROOT"/cloud/lambda_router.py "$dest/cloud/"
}
copy_code "$BUILD/agentcore"
cp "$ROOT/cloud/agentcore_claude_agent.py" "$BUILD/agentcore/main.py"
copy_code "$BUILD/router"
cp "$ROOT/accounts_payable/data/ap.json" "$BUILD/reference/ap.json"

for pkg in agentcore router; do
  find "$BUILD/$pkg" -name __pycache__ -prune -exec rm -rf {} +
  find "$BUILD/$pkg" -type d -exec chmod 755 {} + && find "$BUILD/$pkg" -type f -exec chmod 644 {} +
  (cd "$BUILD/$pkg" && zip -qr "$BUILD/$pkg.zip" .)
  echo "$pkg.zip: $(du -h "$BUILD/$pkg.zip" | cut -f1)"
done
