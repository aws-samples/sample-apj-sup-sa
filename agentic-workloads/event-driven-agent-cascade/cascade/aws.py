# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""One AWS Region for every AWS client in the sample.

Without this, each boto3 client picks its own Region: an AWS profile whose default Region is
us-east-1 would look for the stack there while Bedrock calls go to us-west-2. Every client in the
sample is created here, so they all use the same Region, picked in this order:

1. ``AWS_REGION`` (set automatically in AWS Lambda and AgentCore Runtime)
2. ``AWS_DEFAULT_REGION``
3. ``us-west-2``

Credentials still come from the boto3 default credential chain (environment variables, profile or
SSO, or the compute role in the cloud).
"""
from __future__ import annotations

import os

DEFAULT_REGION = "us-west-2"


def region() -> str:
    """The Region every client uses: AWS_REGION, else AWS_DEFAULT_REGION, else us-west-2."""
    return os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or DEFAULT_REGION


def client(service: str, **kwargs):
    """A boto3 client for ``service`` in ``region()``. boto3 is imported here so local mode can skip it."""
    import boto3

    return boto3.client(service, region_name=kwargs.pop("region_name", None) or region(), **kwargs)


def resource(service: str, **kwargs):
    """A boto3 resource (for example DynamoDB) in ``region()``."""
    import boto3

    return boto3.resource(service, region_name=kwargs.pop("region_name", None) or region(), **kwargs)
