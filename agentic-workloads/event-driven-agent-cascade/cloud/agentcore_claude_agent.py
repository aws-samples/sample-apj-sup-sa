# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Amazon Bedrock AgentCore Runtime entrypoint: the Claude agent the router escalates to.

Payload: {"run_id": "...", "vendor": "V-ACME", "message": "EVENT ..."}. The router invokes one runtime
session per (run, vendor), so the agent's conversation for a vendor stays in this session's memory
across events. Tools read and write the AP system in Amazon DynamoDB and Amazon S3 (accounts_payable/ap_system_dynamodb.py).
"""
from __future__ import annotations

from bedrock_agentcore.runtime import BedrockAgentCoreApp

from accounts_payable.ap_system_dynamodb import DynamoAPSystem
from accounts_payable.claude_agent import build_agent

app = BedrockAgentCoreApp()
_agents: dict[tuple[str, str], object] = {}


@app.entrypoint
def invoke(payload: dict, context) -> dict:
    """Handle one escalation: reuse this (run, vendor)'s Claude agent, run the message, return the reply and token usage."""
    run_id, vendor, message = payload.get("run_id"), payload.get("vendor", "all"), payload.get("message")
    if not run_id or not message:
        return {"error": "payload needs run_id and message"}
    key = (run_id, vendor)
    if key not in _agents:
        _agents[key] = build_agent(DynamoAPSystem(run_id=run_id), caching=True)
    agent = _agents[key]
    before = _usage(agent)
    reply = str(agent(message))
    after = _usage(agent)
    return {"reply": reply, "usage": {k: after[k] - before[k] for k in after}}


def _usage(agent) -> dict:
    """Usage counters of the agent so far; the reply carries this call's delta."""
    u = agent.event_loop_metrics.accumulated_usage
    return {"model_calls": agent.event_loop_metrics.cycle_count, "input_tokens": u.get("inputTokens", 0),
            "output_tokens": u.get("outputTokens", 0), "total_tokens": u.get("totalTokens", 0),
            "cache_read": u.get("cacheReadInputTokens", 0), "cache_write": u.get("cacheWriteInputTokens", 0)}


if __name__ == "__main__":
    app.run()
