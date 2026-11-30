# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Cloud implementation of the AP system: reference data in Amazon S3, run state in Amazon DynamoDB.

* Reference data is one JSON object in a private S3 bucket (seeded once by the stack in infra/app.py) and is cached
  per process: Lambda and AgentCore read it once per cold start.
* Run state lives in one DynamoDB table, partition key ``run_id`` and sort key ``key``:
  ``status#INV-4471``, ``credits#INV-4480``, ``clock``, ``calls#000012``, ``activity#000003``, ...
  Items expire after RUN_TTL_DAYS through DynamoDB TTL, so test runs clean themselves up.

Events of one run are processed one at a time (SQS FIFO, one message group per run), so a run has one
writer at a time; list sequence numbers come from an atomic counter.
"""
from __future__ import annotations

import json
import os
import time
from decimal import Decimal
from functools import lru_cache
from typing import Any

from boto3.dynamodb.conditions import Key

from accounts_payable.ap_system import APSystem
from cascade import aws

RUN_TTL_DAYS = 7
REFERENCE_KEY = "reference/ap.json"
STACK_NAME = os.environ.get("CASCADE_STACK", "event-driven-agent-cascade")


@lru_cache(maxsize=4)
def _reference(bucket: str) -> dict:
    """Load the seeded reference data from S3 once per process (cached)."""
    body = aws.client("s3").get_object(Bucket=bucket, Key=REFERENCE_KEY)["Body"].read()
    return json.loads(body)


def stack_outputs(stack_name: str = STACK_NAME) -> dict[str, str]:
    """Outputs of the deployed CloudFormation stack (queue URL, table and bucket names, ...)."""
    stack = aws.client("cloudformation").describe_stacks(StackName=stack_name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def _to_ddb(value: Any) -> Any:
    """Convert Python values to what DynamoDB accepts (floats become Decimal)."""
    return json.loads(json.dumps(value), parse_float=Decimal)


def _from_ddb(value: Any) -> Any:
    """Convert DynamoDB values back to plain Python (Decimal becomes int or float)."""
    if isinstance(value, list):
        return [_from_ddb(v) for v in value]
    if isinstance(value, dict):
        return {k: _from_ddb(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    return value


class DynamoAPSystem(APSystem):
    """The AP system with reference data in S3 and run state in DynamoDB (cloud mode)."""
    def __init__(self, run_id: str, table_name: str | None = None, bucket: str | None = None) -> None:
        table_name = table_name or os.environ["RUN_STATE_TABLE"]
        bucket = bucket or os.environ["REFERENCE_BUCKET"]
        super().__init__(_reference(bucket), run_id)
        self.table = aws.resource("dynamodb").Table(table_name)

    def _ttl(self) -> int:
        """Expiry time for run-state items, so test runs delete themselves after RUN_TTL_DAYS."""
        return int(time.time()) + RUN_TTL_DAYS * 86400

    def _get(self, key: str) -> Any:
        """Read one run-state item (strongly consistent, so the next event sees the last write)."""
        item = self.table.get_item(Key={"run_id": self.run_id, "key": key}, ConsistentRead=True).get("Item")
        return _from_ddb(item["value"]) if item else None

    def _put(self, key: str, value: Any) -> None:
        """Write one run-state item, with its expiry time."""
        self.table.put_item(Item={"run_id": self.run_id, "key": key, "value": _to_ddb(value), "expires_at": self._ttl()})

    def _append(self, kind: str, item: dict) -> int:
        """Append to a per-run list: an atomic counter gives the sequence number, then the item is written."""
        counter = self.table.update_item(
            Key={"run_id": self.run_id, "key": f"seq#{kind}"},
            UpdateExpression="ADD n :one SET expires_at = :ttl",
            ExpressionAttributeValues={":one": 1, ":ttl": self._ttl()},
            ReturnValues="UPDATED_NEW",
        )
        seq = int(counter["Attributes"]["n"]) - 1
        self._put(f"{kind}#{seq:06d}", item)
        return seq

    def _list(self, kind: str, after: int = -1) -> list[dict]:
        """Read a per-run list in order, paging through DynamoDB results."""
        items, start = [], {}
        lower = f"{kind}#{after + 1:06d}"
        while True:
            page = self.table.query(
                KeyConditionExpression=Key("run_id").eq(self.run_id) & Key("key").between(lower, f"{kind}#999999"),
                ConsistentRead=True, **start)
            items += [_from_ddb(i["value"]) for i in page["Items"]]
            if "LastEvaluatedKey" not in page:
                return items
            start = {"ExclusiveStartKey": page["LastEvaluatedKey"]}
