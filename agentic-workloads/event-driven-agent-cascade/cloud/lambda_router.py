# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""AWS Lambda router: one AP event from Amazon SQS (FIFO) per invocation, through the cascade.

Code and Strands Decider (Amazon SageMaker AI endpoint) handle what they can; escalations go to the Claude agent on
Amazon Bedrock AgentCore Runtime, one runtime session per (run, vendor). The router keeps no state: the
clock, statuses and the activity log live in DynamoDB.
"""
from __future__ import annotations

import hashlib
import json
import os

from accounts_payable.ap_system_dynamodb import DynamoAPSystem
from cascade import CascadeRouter, DeciderClient, aws

_agentcore = aws.client("bedrock-agentcore")
_decider = DeciderClient()  # DECIDER_SAGEMAKER_ENDPOINT


def _session_id(run_id: str, vendor: str) -> str:
    """One AgentCore runtime session per (run, vendor); session IDs must be at least 33 characters."""
    return f"{run_id}-{vendor}-{hashlib.sha256(f'{run_id}/{vendor}'.encode()).hexdigest()[:24]}"


def _escalate(run_id: str, ap: DynamoAPSystem):
    """The escalation callback for this run: invoke the Claude agent on AgentCore and record its token usage."""
    def call(message: str, vendor: str) -> str:
        response = _agentcore.invoke_agent_runtime(
            agentRuntimeArn=os.environ["AGENT_RUNTIME_ARN"],
            runtimeSessionId=_session_id(run_id, vendor),
            contentType="application/json",
            accept="application/json",
            payload=json.dumps({"run_id": run_id, "vendor": vendor, "message": message}).encode(),
        )
        body = json.loads(response["response"].read())
        if "error" in body:
            raise RuntimeError(body["error"])
        ap.log_llm_usage({"vendor": vendor, **body.get("usage", {})})
        return body["reply"]
    return call


def handler(event, context):
    """Lambda entry point: route each SQS message (one event) through the cascade, skipping redeliveries."""
    for record in event["Records"]:
        body = json.loads(record["body"])
        ap = DynamoAPSystem(run_id=body["run_id"])
        if any(a["event_id"] == body["event"]["id"] for a in ap.activity()):
            continue  # already processed (SQS redelivery)
        CascadeRouter(ap, escalate=_escalate(body["run_id"], ap), decider=_decider).handle(body["event"])
    return {"ok": True}
