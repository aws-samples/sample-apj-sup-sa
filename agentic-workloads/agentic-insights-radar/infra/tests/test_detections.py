# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""CloudTrail detections (the internal radar's cloudtrail-detections): on by default, every group a rule and an
alarm on the alarm topic, the deployment's roles left out, and the data key open to these rules only."""

from __future__ import annotations

import json

import pytest
from aws_cdk.assertions import Match

from insights_radar_infra.detections import GROUPS, Group, event_name_matcher

from .conftest import Synth, build, synth


def _excluded_roles(rule: dict) -> list:
    (_, assumed) = rule["EventPattern"]["detail"]["userIdentity"]["$or"]
    return assumed["sessionContext"]["sessionIssuer"]["arn"][0]["anything-but"][
        "wildcard"
    ]


def test_every_group_is_a_rule_and_an_alarm_on_the_alarm_topic(default: Synth) -> None:
    rules = {
        r["Name"]: r
        for r in default.props("AWS::Events::Rule")
        if "-detect-" in str(r.get("Name", ""))
    }
    assert len(rules) == len(GROUPS) == 8
    for group in GROUPS:
        (rule,) = [
            r
            for name, r in rules.items()
            if name.endswith(f"-detect-{group.id.lower()}")
        ]
        pattern = rule["EventPattern"]
        assert pattern["source"] == [group.source]
        assert pattern["detail-type"] == ["AWS API Call via CloudTrail"]
        others, assumed = pattern["detail"]["userIdentity"]["$or"]
        assert others == {"type": [{"anything-but": ["AssumedRole", "AWSService"]}]}
        assert assumed["type"] == ["AssumedRole"]
        excluded = _excluded_roles(rule)
        text = json.dumps(excluded)
        # Roles, never sessions: a caller names its own session (security review 4287d97f #1).
        assert "assumed-role" not in text and ":sts::" not in text
        assert (
            ":role/cdk-*-cfn-exec-role-" in text and ":role/cdk-*-deploy-role-" in text
        )
        # The VPC provider's role by its exact ARN, not a name glob.
        assert "CustomVpcRestrictDefaultSGCustomResourceProviderRole" in text
        assert not [r for r in excluded if isinstance(r, str) and r.count("*") > 1]
        # Only OpenSearch Serverless's service-linked role: Identity Center's creates roles and attaches
        # policies for a caller, so service-linked roles as a whole stay watched (code review 4ff7d95d #6).
        linked = [r for r in text.split('"') if "aws-service-role" in r]
        assert linked and all(
            "aws-service-role/observability.aoss.amazonaws.com/" in r for r in linked
        )
        (target,) = rule["Targets"]
        assert "AlarmsTopic" in json.dumps(target["Arn"]) or "Alarms" in json.dumps(
            target["Arn"]
        )
        assert "BackendFailedEvents" in json.dumps(target["DeadLetterConfig"]["Arn"])
        message = json.dumps(target["InputTransformer"])
        assert group.id in message and "$.detail.userIdentity.arn" in message
    alarms = [
        a
        for a in default.props("AWS::CloudWatch::Alarm")
        if "-detect-" in json.dumps(a.get("AlarmName"))
    ]
    assert len(alarms) == 8
    for alarm in alarms:
        assert (
            alarm["MetricName"] == "TriggeredRules"
            and alarm["Namespace"] == "AWS/Events"
        )
        assert alarm["Threshold"] == 0 and alarm["TreatMissingData"] == "notBreaching"
        assert alarm["AlarmActions"]


def test_the_data_key_lets_only_these_rules_publish(default: Synth) -> None:
    statements = [
        s
        for key in default.props("AWS::KMS::Key")
        for s in key["KeyPolicy"]["Statement"]
        if s.get("Sid") == "AllowDetectionRules"
    ]
    (statement,) = statements
    assert statement["Principal"] == {"Service": "events.amazonaws.com"}
    assert sorted(statement["Action"]) == ["kms:Decrypt", "kms:GenerateDataKey"]
    assert "-detect-*" in json.dumps(statement["Condition"]["ArnLike"]["aws:SourceArn"])
    assert statement["Condition"]["StringEquals"]["aws:SourceAccount"]


def test_turned_off_there_are_no_rules_alarms_or_key_grant(bundles: None) -> None:
    s = synth(securityDetections="false")
    assert not [
        r for r in s.props("AWS::Events::Rule") if "-detect-" in str(r.get("Name", ""))
    ]
    assert not [
        a
        for a in s.props("AWS::CloudWatch::Alarm")
        if "-detect-" in json.dumps(a.get("AlarmName"))
    ]
    assert "AllowDetectionRules" not in json.dumps(s.props("AWS::KMS::Key"))


def test_extra_principals_are_left_out_too(bundles: None) -> None:
    glob = "arn:aws:iam::111122223333:role/PipelineExec-*"
    s = synth(securityDetectionsAllow=f" {glob} ")
    for rule in s.props("AWS::Events::Rule"):
        if "-detect-" in str(rule.get("Name", "")):
            assert glob in _excluded_roles(rule)


@pytest.mark.parametrize(
    "value",
    [
        "PipelineExec-*",  # not an ARN
        "arn:aws:s3:::bucket/*",  # not IAM or STS
        "arn:aws:sts::111122223333:*",  # every principal in the account
        "arn:aws:iam::111122223333:root",  # no path: the whole account
        # Security review 4287d97f #1 and #3: a session ARN names a caller-chosen session; these match
        # every role, every user, or any account.
        "arn:aws:sts::111122223333:assumed-role/PipelineExec-*",
        "arn:aws:iam::111122223333:role/*",
        "arn:aws:iam::111122223333:role/*Pipeline*",
        "arn:aws:iam::111122223333:role/team/*",
        "arn:aws:iam::111122223333:user/ops",
        "arn:aws:iam::*:role/PipelineExec-*",
        ",".join(f"arn:aws:iam::111122223333:role/R{i}-*" for i in range(11)),
    ],
)
def test_an_allow_pattern_that_is_not_a_role_arn_glob_is_refused(
    bundles: None, value: str
) -> None:
    with pytest.raises(ValueError, match="securityDetectionsAllow"):
        build(securityDetectionsAllow=value)


def test_versioning_matches_only_when_it_is_weakened() -> None:
    (s3,) = [g for g in GROUPS if g.id == "DataProtectionChange"]
    matcher = event_name_matcher(s3)
    assert {
        "eventName": [
            "PutBucketPolicy",
            "DeleteBucketPolicy",
            "PutBucketAcl",
            "DeleteBucketEncryption",
            "PutBucketPublicAccessBlock",
            "DeleteBucketPublicAccessBlock",
        ]
    } in matcher["$or"]
    statuses = [
        c for c in matcher["$or"] if c.get("eventName") == ["PutBucketVersioning"]
    ]
    assert [c["requestParameters"]["VersioningConfiguration"] for c in statuses] == [
        {"Status": ["Suspended"]},
        {"MfaDelete": ["Disabled"]},
    ]
    only_narrowed = Group(
        "X", "LOW", "aws.s3", ("PutBucketVersioning",), "x", s3.conditions
    )
    assert "eventName" not in event_name_matcher(only_narrowed)  # no empty plain clause
    assert event_name_matcher(GROUPS[0]) == {"eventName": list(GROUPS[0].event_names)}


def test_the_detections_add_no_nag_findings(default: Synth) -> None:
    errors = default.annotations.find_error(
        "*/Detections/*", Match.string_like_regexp("AwsSolutions-.*")
    )
    warnings = default.annotations.find_warning(
        "*/Detections/*", Match.string_like_regexp("AwsSolutions-.*")
    )
    assert [e.entry.data for e in errors + warnings] == []


def test_outside_us_east_1_the_edge_stack_forwards_iam_events_to_the_main_region(
    bundles: None,
) -> None:
    """Security review 4287d97f #2: IAM's CloudTrail events reach EventBridge only in us-east-1."""
    from aws_cdk.assertions import Annotations, Template

    edge, _main = build(
        "eu-west-1",
        webAclArn="arn:aws:wafv2:us-east-1:111122223333:global/webacl/air/0",
    )
    edge.node.root.synth()  # type: ignore[attr-defined]
    template = Template.from_stack(edge)
    (rule,) = template.find_resources("AWS::Events::Rule").values()
    props = rule["Properties"]
    (iam_group,) = [g for g in GROUPS if g.source == "aws.iam"]
    assert props["EventPattern"]["source"] == ["aws.iam"]
    assert props["EventPattern"]["detail"] == event_name_matcher(iam_group)
    (target,) = props["Targets"]
    assert ":events:eu-west-1:" in json.dumps(
        target["Arn"]
    ) and "event-bus/default" in json.dumps(target["Arn"])
    assert target["RoleArn"]
    errors = Annotations.from_stack(edge).find_error(
        "*", Match.string_like_regexp("AwsSolutions-.*")
    )
    assert [e.entry.data for e in errors] == []
    edge_off, _ = build(
        "eu-west-1",
        webAclArn="arn:aws:wafv2:us-east-1:111122223333:global/webacl/air/0",
        securityDetections="false",
    )
    edge_off.node.root.synth()  # type: ignore[attr-defined]
    assert not Template.from_stack(edge_off).find_resources("AWS::Events::Rule")
