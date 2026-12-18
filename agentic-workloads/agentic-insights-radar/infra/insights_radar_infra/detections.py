# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""CloudTrail detections: calls that should never happen outside a deployment, as the internal radar has them.

Each group is an Amazon EventBridge rule on ``AWS API Call via CloudTrail`` events that sends the call's
who, what and where to the alarm topic, and a CloudWatch alarm on the rule's ``TriggeredRules`` metric, so a
match is on the dashboard as well as in the inbox. The deployment's own roles are left out, because an alarm
that fires on every deploy gets muted: CDK's deploy and CloudFormation execution roles, the CDK provider that
empties the VPC's default security group, and any role patterns the operator adds, matched by role (the
session issuer), never by session name.

The rules see the whole account and Region, as CloudTrail does: a control-plane event cannot say which
deployment it was for, and an IAM role made outside the stack is exactly what should be noticed.

CloudTrail delivers these events to EventBridge only while the account has a trail that logs management
events (EventBridge User Guide, "AWS service events delivered via AWS CloudTrail"). Without one the rules
are in place and never match.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from aws_cdk import Aws, CfnResource, Duration, Stack, Token
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as actions
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sqs as sqs
from constructs import Construct


@dataclass(frozen=True)
class Group:
    id: str
    severity: str
    source: str
    event_names: tuple[str, ...]
    description: str
    # Events that match only with one of these request values as well (the rest match on name alone).
    conditions: Mapping[str, tuple[dict[str, Any], ...]] = field(default_factory=dict)


GROUPS: tuple[Group, ...] = (
    Group(
        "AuditTrailTampering",
        "HIGH",
        "aws.cloudtrail",
        ("DeleteTrail", "StopLogging", "UpdateTrail", "PutEventSelectors"),
        "CloudTrail deleted, stopped, or its event selectors narrowed",
    ),
    Group(
        "IamPrivilegeChange",
        "HIGH",
        "aws.iam",
        (
            "AttachRolePolicy",
            "AttachUserPolicy",
            "CreateAccessKey",
            "CreateRole",
            "CreateUser",
            "PutRolePolicy",
            "PutUserPolicy",
            "UpdateAssumeRolePolicy",
            "DeleteRolePermissionsBoundary",
            "DeleteUserPermissionsBoundary",
            "SetDefaultPolicyVersion",
            "DeactivateMFADevice",
            # Code review 4287d97f #3: the same widening by another call. CreatePolicyVersion with
            # SetAsDefault never emits SetDefaultPolicyVersion.
            "CreatePolicyVersion",
            "AttachGroupPolicy",
            "PutGroupPolicy",
            "AddUserToGroup",
            "CreateLoginProfile",
            "UpdateLoginProfile",
        ),
        "IAM identity or policy change that creates or widens access",
    ),
    Group(
        "GuardDutyTampering",
        "HIGH",
        "aws.guardduty",
        (
            "DeleteDetector",
            "DisassociateFromMasterAccount",
            "DisassociateFromAdministratorAccount",
            "UpdateDetector",
            "CreateFilter",
            "UpdateFilter",
            # A trusted IP list suppresses findings from those addresses.
            "CreateIPSet",
            "UpdateIPSet",
            "DeleteMembers",
        ),
        "GuardDuty disabled, unlinked, or filtered",
    ),
    Group(
        # A runtime's settings and the web search gateway's target can be changed without a deploy, and
        # nothing else would notice.
        "GenAiControlTampering",
        "HIGH",
        "aws.bedrock-agentcore",
        (
            "UpdateGateway",
            "DeleteGateway",
            "CreateGatewayTarget",
            "UpdateGatewayTarget",
            "DeleteGatewayTarget",
            "UpdateAgentRuntime",
            "DeleteAgentRuntime",
            "UpdateMemory",
            "DeleteMemory",
            "UpdateOauth2CredentialProvider",
            "UpdateApiKeyCredentialProvider",
        ),
        "AgentCore gateway, runtime or memory changed or deleted outside a deployment",
    ),
    Group(
        # One guardrail screens every model call: a weaker version, or an edit, changes them all.
        "GuardrailTampering",
        "HIGH",
        "aws.bedrock",
        ("DeleteGuardrail", "UpdateGuardrail", "CreateGuardrailVersion"),
        "Bedrock Guardrail deleted, weakened, or given a new version",
    ),
    Group(
        # Neptune and OpenSearch Serverless are reachable only inside the VPC: this is how that is undone.
        "NetworkExposureChange",
        "MEDIUM",
        "aws.ec2",
        (
            "AuthorizeSecurityGroupIngress",
            "AuthorizeSecurityGroupEgress",
            "RevokeSecurityGroupIngress",
            "ModifySecurityGroupRules",
            "CreateRoute",
            "ReplaceRoute",
            "DeleteRoute",
            "ReplaceRouteTableAssociation",
            "DeleteNetworkAclEntry",
            "CreateNetworkAclEntry",
            "ReplaceNetworkAclEntry",
            "ModifyVpcEndpoint",
        ),
        "VPC network exposure changed (security group, route, network ACL, endpoint)",
    ),
    Group(
        # Turning versioning on is routine (every new bucket); only suspending it or turning MFA delete off
        # weakens anything.
        "DataProtectionChange",
        "HIGH",
        "aws.s3",
        (
            "PutBucketVersioning",
            "PutBucketPolicy",
            "DeleteBucketPolicy",
            "PutBucketAcl",
            "DeleteBucketEncryption",
            # CloudTrail logs the bucket-level calls under these names, not PutPublicAccessBlock.
            "PutBucketPublicAccessBlock",
            "DeleteBucketPublicAccessBlock",
        ),
        "S3 durability, public access block or access control changed",
        conditions={
            "PutBucketVersioning": (
                {
                    "requestParameters": {
                        "VersioningConfiguration": {"Status": ["Suspended"]}
                    }
                },
                {
                    "requestParameters": {
                        "VersioningConfiguration": {"MfaDelete": ["Disabled"]}
                    }
                },
            )
        },
    ),
    Group(
        "KmsKeyDestruction",
        "HIGH",
        "aws.kms",
        ("ScheduleKeyDeletion", "DisableKey", "DisableKeyRotation", "PutKeyPolicy"),
        "KMS key scheduled for deletion, disabled, or its policy changed",
    ),
)


def event_name_matcher(group: Group) -> dict[str, Any]:
    """The ``eventName`` part of a rule's detail pattern: names with request-value conditions match only with
    one of them (an EventBridge ``$or``), the rest on the name alone."""
    plain = [n for n in group.event_names if n not in group.conditions]
    narrowed = [
        {"eventName": [name], **clause}
        for name, clauses in group.conditions.items()
        for clause in clauses
    ]
    if not narrowed:
        return {"eventName": list(group.event_names)}
    return {"$or": ([{"eventName": plain}] if plain else []) + narrowed}


def deploy_roles(stack: Stack, extra: Sequence[str] = ()) -> list[str]:
    """IAM role ARNs (globs) whose calls are expected: CDK's deploy and CloudFormation execution roles of
    this account (``cdk-*``: any bootstrap qualifier), the exact role of the CDK provider that
    empties the VPC's default security group, and the operator's own. Other roles of this stack stay
    watched: a function or agent runtime role making these calls is what the rules exist for.

    Security review 4287d97f #1: these are matched against the session issuer (the role), never the
    session ARN, whose last part the caller names on ``sts:AssumeRole``."""
    role = f"arn:{Aws.PARTITION}:iam::{Aws.ACCOUNT_ID}:role"
    roles = [
        # Any Region of this account: the edge stack deploys from us-east-1 with that Region's roles.
        f"{role}/cdk-*-cfn-exec-role-{Aws.ACCOUNT_ID}-*",
        f"{role}/cdk-*-deploy-role-{Aws.ACCOUNT_ID}-*",
    ]
    # ec2.Vpc(restrict_default_security_group=True): revokes the default security group's rules at deploy.
    # find_child, not try_: if CDK renames the provider, synth fails here instead of every deploy alarming.
    provider = stack.node.find_child(
        "Custom::VpcRestrictDefaultSGCustomResourceProvider"
    )
    cfn = provider.node.find_child("Role")
    assert isinstance(cfn, CfnResource)
    roles.append(Token.as_string(cfn.get_att("Arn")))
    # OpenSearch Serverless's service-linked role modifies its VPC endpoint on a deploy (code review 4287d97f
    # #5). Only that one: other service-linked roles, such as IAM Identity Center's, create roles and attach
    # policies for a caller, so they stay watched (code review 4ff7d95d #6).
    roles.append(f"{role}/aws-service-role/observability.aoss.amazonaws.com/*")
    return [*roles, *extra]


def actor_matcher(roles: Sequence[str]) -> dict[str, Any]:
    """The ``userIdentity`` part of a rule's detail pattern: IAM users, root and federated callers always
    match; an assumed role matches unless its role is one of ``roles``. Calls AWS services make on their
    own (``AWSService``, no caller ARN) are left out, as they were when the rules matched the caller ARN."""
    return {
        "$or": [
            {"type": [{"anything-but": ["AssumedRole", "AWSService"]}]},
            {
                "type": ["AssumedRole"],
                "sessionContext": {
                    "sessionIssuer": {
                        "arn": [{"anything-but": {"wildcard": list(roles)}}]
                    }
                },
            },
        ]
    }


# Services whose CloudTrail events reach EventBridge only in us-east-1, as global services' events do
# (EventBridge User Guide, "AWS service events delivered via AWS CloudTrail").
GLOBAL_SOURCES = frozenset({"aws.iam"})


class GlobalEventForwarder(Construct):
    """In us-east-1 (the edge stack), sends the global groups' events to the main Region's default event
    bus, where that Region's rules match and alarm on them as on its own. Security review 4287d97f #2:
    outside us-east-1 the IAM rule could never fire, and its alarm stayed green over nothing."""

    def __init__(self, scope: Construct, cid: str, *, prefix: str, region: str) -> None:
        super().__init__(scope, cid)
        bus = events.EventBus.from_event_bus_arn(
            self,
            "MainBus",
            f"arn:{Aws.PARTITION}:events:{region}:{Aws.ACCOUNT_ID}:event-bus/default",
        )
        for group in GROUPS:
            if group.source not in GLOBAL_SOURCES:
                continue
            rule = events.Rule(
                self,
                group.id,
                rule_name=f"{prefix}-forward-{group.id.lower()}-{region}",
                description=f"Forwards {group.description} (CloudTrail, global) to {region}.",
                event_pattern=events.EventPattern(
                    source=[group.source],
                    detail_type=["AWS API Call via CloudTrail"],
                    # The main Region's rule leaves out the deployment's roles: this one forwards every call.
                    detail=event_name_matcher(group),
                ),
            )
            rule.add_target(targets.EventBus(bus))


class Detections(Construct):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        *,
        prefix: str,
        topic: sns.ITopic,
        key: kms.IKey,
        failed_events: sqs.IQueue,
        allow: Sequence[str] = (),
    ) -> None:
        super().__init__(scope, cid)
        roles = deploy_roles(Stack.of(self), allow)
        on_alarm = actions.SnsAction(topic)
        self.rules: list[events.Rule] = []
        self.alarms: list[cw.Alarm] = []
        for group in GROUPS:
            rule = events.Rule(
                self,
                group.id,
                rule_name=f"{prefix}-detect-{group.id.lower()}",
                description=f"[{group.severity}] {group.description} (CloudTrail detection).",
                event_pattern=events.EventPattern(
                    source=[group.source],
                    detail_type=["AWS API Call via CloudTrail"],
                    detail={
                        **event_name_matcher(group),
                        # Denied calls match too: a refused privilege change is a signal as well.
                        "userIdentity": actor_matcher(roles),
                    },
                ),
            )
            rule.add_target(
                targets.SnsTopic(
                    topic,
                    # A notification SNS refuses is kept with the stack's other failed events (alarmed).
                    dead_letter_queue=failed_events,
                    message=events.RuleTargetInput.from_object(
                        {
                            "detection": group.id,
                            "severity": group.severity,
                            "description": group.description,
                            "deployment": prefix,
                            "eventName": events.EventField.from_path(
                                "$.detail.eventName"
                            ),
                            "principal": events.EventField.from_path(
                                "$.detail.userIdentity.arn"
                            ),
                            "role": events.EventField.from_path(
                                "$.detail.userIdentity.sessionContext.sessionIssuer.arn"
                            ),
                            "sourceIp": events.EventField.from_path(
                                "$.detail.sourceIPAddress"
                            ),
                            "eventTime": events.EventField.from_path(
                                "$.detail.eventTime"
                            ),
                            "awsRegion": events.EventField.from_path(
                                "$.detail.awsRegion"
                            ),
                            "errorCode": events.EventField.from_path(
                                "$.detail.errorCode"
                            ),
                        }
                    ),
                )
            )
            alarm = cw.Alarm(
                self,
                f"{group.id}Alarm",
                alarm_name=f"{prefix}-detect-{group.id}",
                alarm_description=(
                    f"[{group.severity}] {group.description}. The alarm email names the call, who made it and "
                    "from where. Expected count is zero outside a deliberate change: the deployment's roles are "
                    "left out of the rule, so a match means another principal did this."
                ),
                metric=cw.Metric(
                    namespace="AWS/Events",
                    metric_name="TriggeredRules",
                    dimensions_map={"RuleName": rule.rule_name},
                    statistic="Sum",
                    period=Duration.minutes(5),
                ),
                threshold=0,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                # A rule that never matches has no data: that is the healthy state.
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            )
            alarm.add_alarm_action(on_alarm)
            self.rules.append(rule)
            self.alarms.append(alarm)
        # The topic is on the data key: EventBridge needs it to publish, for these rules only.
        key.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowDetectionRules",
                principals=[iam.ServicePrincipal("events.amazonaws.com")],
                actions=["kms:Decrypt", "kms:GenerateDataKey"],
                # In a key policy "*" is this key and nothing else (KMS key policy rules).
                resources=["*"],
                conditions={
                    "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:{Aws.PARTITION}:events:{Aws.REGION}:{Aws.ACCOUNT_ID}:rule/{prefix}-detect-*"
                    },
                },
            )
        )
