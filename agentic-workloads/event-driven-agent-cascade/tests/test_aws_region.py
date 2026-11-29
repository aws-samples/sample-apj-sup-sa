# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Every AWS client uses one Region: AWS_REGION, else AWS_DEFAULT_REGION, else us-west-2."""
from cascade import aws


def test_aws_region_wins(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    assert aws.region() == "ap-southeast-2"
    assert aws.client("sqs").meta.region_name == "ap-southeast-2"
    assert aws.resource("dynamodb").meta.client.meta.region_name == "ap-southeast-2"


def test_default_region_then_fallback(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    assert aws.region() == "eu-west-1"
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    assert aws.region() == "us-west-2"


def test_profile_region_is_ignored(monkeypatch, tmp_path):
    """A profile whose Region is us-east-1 must not pull clients away from AWS_REGION."""
    config = tmp_path / "config"
    config.write_text("[default]\nregion = us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    assert aws.client("cloudformation").meta.region_name == "us-west-2"


def test_decider_client_uses_shared_region(monkeypatch):
    from cascade import DeciderClient

    monkeypatch.setenv("AWS_REGION", "ap-northeast-1")
    assert DeciderClient(sagemaker_endpoint="x").region == "ap-northeast-1"
