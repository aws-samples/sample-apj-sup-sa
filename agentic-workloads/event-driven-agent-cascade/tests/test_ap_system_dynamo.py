# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The cloud AP system (DynamoDB + S3) follows the same rules as the in-memory one (mocked AWS, no account needed)."""
import json

import boto3
import pytest
from moto import mock_aws

from accounts_payable import ap_system_dynamodb
from accounts_payable.ap_system import load_reference


@pytest.fixture
def cloud_ap():
    with mock_aws():
        boto3.client("s3").create_bucket(Bucket="ref", CreateBucketConfiguration={"LocationConstraint": "us-west-2"})
        boto3.client("s3").put_object(Bucket="ref", Key=ap_system_dynamodb.REFERENCE_KEY, Body=json.dumps(load_reference()))
        boto3.client("dynamodb").create_table(
            TableName="runs", BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}, {"AttributeName": "key", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "key", "KeyType": "RANGE"}])
        ap_system_dynamodb._reference.cache_clear()
        yield lambda run_id: ap_system_dynamodb.DynamoAPSystem(run_id=run_id, table_name="runs", bucket="ref")


def test_state_clock_and_rules_round_trip(cloud_ap):
    ap = cloud_ap("run-a")
    ap.set_clock("Mon 08:00")
    assert ap.exception("EX-01") is None
    ap.set_clock("Tue 16:30")
    ap.apply_credit("CN-220", "INV-4480", by="code")
    assert ap.match("INV-4480")["matched"]
    ap.approve("INV-4480", "matched after credit note", by="code")
    assert "only a manager decision" in ap.hold("INV-4480", "x")["error"]
    assert cloud_ap("run-a").status("INV-4480") == "approved"  # persisted
    assert cloud_ap("run-b").status("INV-4480") == "open"  # runs are isolated


def test_activity_log_and_escalation_marker(cloud_ap):
    ap = cloud_ap("run-c")
    for n in range(3):
        ap.log_activity({"event_id": f"evt-{n}", "layer": "code", "actions": ["x"]})
    ap.mark_escalation(1)
    assert [a["event_id"] for a in ap.activity(after=ap.last_escalation())] == ["evt-2"]
    assert len(ap.calls()) == 0 and len(ap.activity()) == 3
