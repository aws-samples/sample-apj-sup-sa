#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# Remove an Agentic Insights Radar deployment.
#
#   ./deployment/destroy.sh [--stack <name>] [--purge] [--delete-backups] [--yes]
#
# The stack is --stack, or the one AIR_PREFIX names (AgenticInsightsRadar for the default prefix). The
# script prints the account, Region and stack, lists the stack's stateful resources, and deletes nothing
# until you type the stack name. --yes skips that question and is accepted only with an explicit --stack,
# so automation always names what it deletes.
#
# With retainData=true (the default) tables, buckets, the user pool, the data key and the digest secrets are kept; the list
# is saved to build/purge-<stack>-<region>.json so you can delete them later. --purge deletes them right
# after the stack. The graph (Amazon Neptune) is not kept as a cluster: with retainData=true the delete
# takes a final snapshot of it, which the list records and --purge deletes; the script switches the
# cluster's deletion protection off once you have confirmed, or the delete could not start. Even with
# retainData=true the stack itself deletes the search collection (rebuilt from the graph), the
# knowledge base, the chat history (AgentCore Memory), the runtimes and the run-token key.
#
# A backup vault from backupPlan=true is the one thing --purge keeps: its recovery points are encrypted
# with the data key, so --purge also keeps that key. --delete-backups (only with --purge) deletes the
# vault, every recovery point in it, and then the key.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=deployment/common.sh
source "$ROOT/deployment/common.sh"

PURGE=0; YES=0; STACK=""; DELETE_BACKUPS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --purge) PURGE=1 ;;
    --delete-backups) DELETE_BACKUPS=1 ;;
    --yes) YES=1 ;;
    --stack) [[ $# -ge 2 ]] || air_die "--stack needs a stack name"; STACK="$2"; shift ;;
    *) echo "usage: destroy.sh [--stack <name>] [--purge] [--delete-backups] [--yes]" >&2; exit 2 ;;
  esac
  shift
done
[[ "$YES" == 0 || -n "$STACK" ]] || air_die "--yes needs --stack <name>: name the stack you want deleted"
[[ "$DELETE_BACKUPS" == 0 || "$PURGE" == 1 ]] || air_die "--delete-backups needs --purge: it deletes the backup vault and its recovery points"
[[ -n "$STACK" ]] || STACK="$(air_stack "${AIR_PREFIX:-air}")"
PREFIX="$(air_prefix_of "$STACK")"

# The same checks as deploy.sh: uv is needed to synthesise the app (infra/cdk.json), and without it
# the destroy used to fail at synth, after the typed confirmation (P2-058).
air_check_tools
ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGION="$(air_region)"
export AWS_REGION="$REGION" CDK_DEFAULT_ACCOUNT="$ACCOUNT" CDK_DEFAULT_REGION="$REGION"
echo "Account $ACCOUNT, Region $REGION, stack $STACK"
STATUS="$(air_stack_status "$STACK")"
case "$STATUS" in
  NONE) air_die "there is no stack $STACK in account $ACCOUNT, Region $REGION (check AWS_REGION and --stack or AIR_PREFIX)" ;;
  *_IN_PROGRESS)
    air_die "stack $STACK is $STATUS: wait for it to finish (aws cloudformation describe-stacks --stack-name $STACK), then run this again" ;;
  UPDATE_ROLLBACK_FAILED)
    air_die "stack $STACK is UPDATE_ROLLBACK_FAILED: run 'aws cloudformation continue-update-rollback --stack-name $STACK', wait for UPDATE_ROLLBACK_COMPLETE, then run this again" ;;
esac

ARGS=(-c adminEmail=destroy@example.invalid -c "prefix=$PREFIX")
cd "$ROOT/infra"
# Synthesising the app needs the deployment bundles. A checkout that never ran deploy.sh gets empty
# stand-ins for the destroy only; nothing is uploaded when stacks are deleted.
PLACEHOLDERS=()
for d in lambda agents; do
  if [[ ! -d "$ROOT/build/$d" ]]; then
    mkdir -p "$ROOT/build/$d" && touch "$ROOT/build/$d/.destroy-placeholder" && PLACEHOLDERS+=("$ROOT/build/$d")
  fi
done
cleanup() { for p in ${PLACEHOLDERS[@]+"${PLACEHOLDERS[@]}"}; do rm -rf "$p"; done; }  # bash 3.2-safe
trap cleanup EXIT
if [[ "$REGION" != us-east-1 ]]; then
  # Synthesising the main stack needs an ACL ARN; destroy never reads it.
  ARGS+=(-c "webAclArn=arn:aws:wafv2:us-east-1:$ACCOUNT:global/webacl/destroy/0")
fi

# The stack's stateful resources, recorded while the stack still exists. Without --purge this is the
# inventory of what is kept, so it can be found and deleted later.
mkdir -p "$ROOT/build"
PLAN="$ROOT/build/purge-$STACK-$REGION.json"
# Outside us-east-1 the edge stack lives in us-east-1 and keeps its WAF log group (a fixed name the
# next deploy would collide with) and its KMS key, so it is recorded with the main stack (P2-004).
PLAN_ALSO=()
if [[ "$REGION" != us-east-1 ]]; then PLAN_ALSO+=("$STACK-$REGION-Edge@us-east-1"); fi
echo "Stateful resources of $STACK (deleted with the stack, or kept when it retains data):"
python3 "$ROOT/deployment/purge.py" plan "$STACK" "$PLAN" ${PLAN_ALSO[@]+"${PLAN_ALSO[@]}"}
if [[ "$PURGE" == 1 ]]; then
  echo "With --purge, every resource above is deleted with all its data (the list is saved in $PLAN)."
  if [[ "$DELETE_BACKUPS" == 1 ]]; then
    echo "With --delete-backups, a backup vault above is deleted with every recovery point in it."
  else
    echo "A backup vault above is kept, and so is every KMS key its recovery points need (they are"
    echo "encrypted with the data key). Add --delete-backups to delete the backups and the key too."
  fi
else
  echo "Resources the stack keeps stay after the destroy. The list is saved in $PLAN;"
  echo "delete them later with: python3 deployment/purge.py apply $PLAN"
fi
if [[ "$YES" != 1 ]]; then
  [[ -t 0 ]] || air_die "not a terminal: pass --stack $STACK --yes to delete without the question"
  read -r -p "Delete $STACK in $REGION? Type the stack name to confirm: " answer
  [[ "$answer" == "$STACK" ]] || { echo "Not confirmed; nothing was deleted." >&2; exit 1; }
fi

# The graph cluster's deletion protection guards it against an accidental delete; this one is confirmed,
# and the stack's removal policy takes the final snapshot (retainData=true) before the cluster goes.
# If anything stops the script before the stack is gone (the delete failing, an error, Ctrl-C), the
# protection goes back on (code review 3286fc3 #8, 436ea04 #3). The CDK CLI is made ready first, so a failed
# install never finds the cluster unprotected.
air_cdk
UNPROTECTED=()
STARTED=()
reprotect() {
  local cluster
  for cluster in ${STARTED[@]+"${STARTED[@]}"}; do
    # Left running, not stopped again: the next run of this script needs it up (code review bf98684 #4).
    # Not when the failed stack delete removed it already (code review 0ce1412 #6).
    local seen
    seen="$(aws neptune describe-db-clusters --db-cluster-identifier "$cluster" \
      --query 'DBClusters[0].DBClusterIdentifier' --output text 2>&1 || true)"
    [[ "$seen" == *DBClusterNotFoundFault* ]] && continue
    echo "note: the graph cluster $cluster was stopped; this script started it, so it is running (and billed) now." >&2
    echo "  Stop it again if you are not retrying soon: aws neptune stop-db-cluster --db-cluster-identifier $cluster" >&2
  done
  STARTED=()
  for cluster in ${UNPROTECTED[@]+"${UNPROTECTED[@]}"}; do  # bash 3.2-safe
    # Interrupted during the stack delete, which goes on without this script: turning protection on now would make
    # the cluster's delete fail and leave it running (code review 0eb1ee0 #4).
    # A status that cannot be read (throttled, an expired session) may be that delete too (code review b6bd14f #3).
    # Read from stdout alone, so a warning on stderr does not hide the status (code review 73d990a #2).
    local status err
    err="$(mktemp)"
    if ! status="$(aws cloudformation describe-stacks --stack-name "$STACK" --query 'Stacks[0].StackStatus' \
        --output text 2>"$err")" && ! grep -q "does not exist" "$err"; then
      status="unknown (could not be read)"
    fi
    rm -f "$err"
    if [[ "$status" == DELETE_IN_PROGRESS || "$status" == unknown* ]]; then
      echo "note: the stack is $status, so the graph cluster $cluster keeps deletion protection off." >&2
      echo "  If that delete fails, switch it back on:" >&2
      echo "  aws neptune modify-db-cluster --db-cluster-identifier $cluster --deletion-protection --apply-immediately" >&2
      continue
    fi
    if aws neptune modify-db-cluster --db-cluster-identifier "$cluster" --deletion-protection \
        --apply-immediately >/dev/null 2>&1; then
      echo "Deletion protection of the graph cluster $cluster is back on." >&2
    elif [[ "$(aws neptune describe-db-clusters --db-cluster-identifier "$cluster" \
        --query 'DBClusters[0].DBClusterIdentifier' --output text 2>&1 >/dev/null)" == *DBClusterNotFoundFault* ]]; then
      # The stack delete removed it before a later resource failed (code review cdba815 #5).
      echo "The graph cluster $cluster was already deleted with the stack." >&2
    else
      echo "warning: the graph cluster $cluster may still be up with deletion protection OFF. Switch it back on:" >&2
      echo "  aws neptune modify-db-cluster --db-cluster-identifier $cluster --deletion-protection --apply-immediately" >&2
    fi
  done
  UNPROTECTED=()
}
# One EXIT trap for both: the placeholders' cleanup above must still run.
trap 'reprotect; cleanup' EXIT
trap 'exit 130' INT TERM
# Polls the cluster until its status and protection match the glob $2. The AWS CLI has no Neptune cluster
# waiter (only db-instance-available/-deleted; code review 7b78851 #1).
settle_cluster() {
  local cluster="$1" want="$2" state try
  for ((try = 1; ; try++)); do
    state="$(aws neptune describe-db-clusters --db-cluster-identifier "$cluster" \
      --query 'DBClusters[0].[Status,DeletionProtection]' --output text)"
    # shellcheck disable=SC2053  # $want is a glob on purpose
    [[ "$state" == $want ]] && return 0
    if ((try >= ${AIR_DESTROY_WAIT_TRIES:-80})); then
      air_die "the graph cluster $cluster did not settle (status and protection: $state); nothing was deleted"
    fi
    sleep "${AIR_DESTROY_WAIT_SECONDS:-15}"
  done
}
# Reads one field of a graph cluster into FIELD. Returns 1 when the cluster is gone: an earlier run's stack
# delete removed it before another resource failed, and the stack still lists it (code review e82ca5c #1). Any
# other failure (throttling, an expired session) stops the script before anything is deleted, rather than
# reading as "not protected" and leaving the protection on for the delete to fail on (code review e82ca5c #3).
FIELD=""
cluster_field() {
  local out
  if out="$(aws neptune describe-db-clusters --db-cluster-identifier "$1" \
      --query "DBClusters[0].$2" --output text 2>&1)"; then
    FIELD="$out"
    return 0
  fi
  [[ "$out" == *DBClusterNotFoundFault* ]] && return 1
  air_die "could not read the graph cluster $1 ($out); nothing was deleted"
}
# Read first: a failing substitution in a for list does not trip set -e, and the delete would then meet a
# protected cluster (code review cdba815 #3).
CLUSTERS="$(aws cloudformation list-stack-resources --stack-name "$STACK" \
    --query "StackResourceSummaries[?ResourceType=='AWS::Neptune::DBCluster'].PhysicalResourceId" --output text)" \
  || air_die "could not list the resources of $STACK; nothing was deleted"
for CLUSTER in $CLUSTERS; do
  [[ "$CLUSTER" == None ]] && continue
  # A stopped cluster can be neither changed nor deleted: it is started first (code review d8b02af #3). One on
  # its way to stopped or available is waited for first (code review bf98684 #3).
  GONE=0
  for ((try = 1; ; try++)); do
    cluster_field "$CLUSTER" Status || { GONE=1; break; }
    STATUS="$FIELD"
    case "$STATUS" in stopping* | starting*) ;; *) break ;; esac
    if ((try >= ${AIR_DESTROY_WAIT_TRIES:-80})); then
      air_die "the graph cluster $CLUSTER is still $STATUS; nothing was deleted"
    fi
    sleep "${AIR_DESTROY_WAIT_SECONDS:-15}"
  done
  if [[ "$GONE" == 1 ]]; then
    echo "The graph cluster $CLUSTER was already deleted by an earlier stack delete."
    continue
  fi
  if [[ "$STATUS" == stopped* ]]; then
    echo "The graph cluster $CLUSTER is stopped; starting it, since a stopped cluster cannot be deleted."
    aws neptune start-db-cluster --db-cluster-identifier "$CLUSTER" >/dev/null
    STARTED+=("$CLUSTER")
    settle_cluster "$CLUSTER" 'available*'
  fi
  # A cluster deployed without protection (retainData=false) is left as it is, so a failed delete does not switch
  # on a protection its template does not have (code review 4c23187 #5).
  cluster_field "$CLUSTER" DeletionProtection || continue
  [[ "$FIELD" == True* ]] || continue
  echo "Switching off deletion protection of the graph cluster $CLUSTER (the delete snapshots it first when it retains data)."
  UNPROTECTED+=("$CLUSTER")
  aws neptune modify-db-cluster --db-cluster-identifier "$CLUSTER" --no-deletion-protection --apply-immediately >/dev/null
  # The call returns while the cluster is still modifying; a delete started then can fail (code review e91cf5d #4).
  settle_cluster "$CLUSTER" 'available*False'
done

# The main stack depends on the edge stack, so --all removes the distribution before its web ACL.
# A failed delete used to end here under set -e with no word on what was left: --purge had deleted
# nothing, and a web-search gateway that AgentCore could not delete (r3 P3-001, P3-014) needs its
# own steps before any retry can succeed.
# The plan's time moves up to now, after the prompt and the cluster waits: only a snapshot made from here on is
# the stack's final one (code review 5648b3a #1).
python3 "$ROOT/deployment/purge.py" stamp "$STACK" "$PLAN"
if ! "$CDK" destroy --all --force "${ARGS[@]}"; then
  echo "error: the stack was not deleted ($(air_stack_status "$STACK")). Nothing was purged." >&2
  reprotect
  echo "Its failed resources: aws cloudformation describe-stack-events --stack-name $STACK \\" >&2
  echo "  --query \"StackEvents[?ResourceStatus=='DELETE_FAILED'].[LogicalResourceId,ResourceStatusReason]\" --output text" >&2
  echo "A DELETE_FAILED web-search gateway (AgentsWebSearchGateway...) needs the implementation guide's" >&2
  echo "\"Clearing an orphaned web-search gateway\" first. Then run this script again; the list of what" >&2
  echo "the stack keeps is saved in $PLAN (python3 deployment/purge.py apply $PLAN, once the stack is gone)." >&2
  exit 1
fi
UNPROTECTED=()  # deleted with the stack: nothing to switch back on
STARTED=()
if [[ "$PURGE" == 1 ]]; then
  APPLY=("$PLAN")
  if [[ "$DELETE_BACKUPS" == 1 ]]; then APPLY+=(--delete-backups); fi
  echo "Deleting what the stack kept:"
  python3 "$ROOT/deployment/purge.py" apply "${APPLY[@]}" || {
    echo "Some resources were not deleted. Retry with: python3 deployment/purge.py apply ${APPLY[*]}" >&2
    exit 1
  }
fi
