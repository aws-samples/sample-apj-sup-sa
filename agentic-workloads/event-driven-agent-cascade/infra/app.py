# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""AWS Cloud Development Kit (AWS CDK) app for the cloud mode of the event-driven agent cascade.

    events -> Amazon SQS (FIFO) -> AWS Lambda router (code + Strands Decider on Amazon SageMaker AI)
                                        | escalations only
                                        v
                         Amazon Bedrock AgentCore Runtime: Claude agent (one session per run and vendor)
    AP system: reference data in Amazon S3 (seeded once), run state in Amazon DynamoDB (per run_id, TTL)

The stack creates no public endpoints: the queue, table and bucket are private, and calls require IAM credentials.
Build the packages first: infra/build_packages.sh. Strands Decider is deployed separately with the
upstream Strands Decider SageMaker stack; pass its endpoint name with -c decider_endpoint=<name>.
"""
import os
import re
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_assets as assets
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_sqs as sqs
from constructs import Construct

BUILD = Path(__file__).resolve().parent / "build"
DEFAULT_STACK = "event-driven-agent-cascade"


def runtime_name(stack_name: str) -> str:
    """AgentCore runtime names must be unique per account and Region: derive one from the stack name."""
    if stack_name == DEFAULT_STACK:
        return "ap_event_cascade_agent"
    return ("ap_" + re.sub(r"[^A-Za-z0-9]", "_", stack_name))[:48]


def skip_checks(construct, **reasons: str) -> None:
    """Record Checkov checks that do not apply to this sample, with the reason, in the template metadata."""
    resource = construct if isinstance(construct, cdk.CfnResource) else construct.node.default_child
    resource.add_metadata("checkov", {"skip": [{"id": check, "comment": why} for check, why in reasons.items()]})


class CascadeStack(cdk.Stack):
    """Everything cloud mode needs, except the Decider endpoint (deployed with the upstream Strands Decider stack)."""
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        decider_endpoint = self.node.try_get_context("decider_endpoint") or "strands-decider-2b-qwen3-5-v1-2610"
        model_id = self.node.try_get_context("model_id") or "us.anthropic.claude-sonnet-5-5"

        # ---------------------------------------------------------- AP system
        bucket = s3.Bucket(
            self, "ReferenceBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        skip_checks(bucket, CKV_AWS_18="Reference data for a sample, written only by the stack; enable access logging for real data.")
        s3deploy.BucketDeployment(
            self, "SeedReferenceData",
            sources=[s3deploy.Source.asset(str(BUILD / "reference"))],
            destination_bucket=bucket,
            destination_key_prefix="reference/",
        )
        table = dynamodb.Table(
            self, "RunState",
            partition_key=dynamodb.Attribute(name="run_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="key", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.DESTROY,
        )
        skip_checks(table, CKV_AWS_119="Encrypted with an AWS owned key; use a customer managed AWS KMS key if your policy requires one.")

        # ---------------------------------------------------------- Claude agent on AgentCore Runtime
        agent_code = assets.Asset(self, "AgentCode", path=str(BUILD / "agentcore.zip"))
        agent_role = iam.Role(
            self, "AgentRuntimeRole",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ),
        )
        agent_code.grant_read(agent_role)
        table.grant_read_write_data(agent_role)
        bucket.grant_read(agent_role, "reference/*")
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            resources=["arn:aws:bedrock:*::foundation-model/anthropic.*",
                       f"arn:aws:bedrock:*:{self.account}:inference-profile/*"],
        ))
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams"],
            resources=[f"arn:aws:logs:{self.region}:{self.account}:log-group:/aws/bedrock-agentcore/runtimes/*"],
        ))
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["logs:DescribeLogGroups"], resources=[f"arn:aws:logs:{self.region}:{self.account}:log-group:*"],
        ))
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["xray:PutTraceSegments", "xray:PutTelemetryRecords"], resources=["*"],
        ))
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "bedrock-agentcore"}},
        ))
        agent_role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:GetWorkloadAccessToken", "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                     "bedrock-agentcore:GetWorkloadAccessTokenForUserId"],
            resources=[f"arn:aws:bedrock-agentcore:{self.region}:{self.account}:workload-identity-directory/default",
                       f"arn:aws:bedrock-agentcore:{self.region}:{self.account}:workload-identity-directory/default/workload-identity/*"],
        ))
        runtime = agentcore.CfnRuntime(
            self, "AgentRuntime",
            agent_runtime_name=runtime_name(construct_id),
            description="Claude agent for escalated AP events (event-driven agent cascade sample)",
            role_arn=agent_role.role_arn,
            agent_runtime_artifact=agentcore.CfnRuntime.AgentRuntimeArtifactProperty(
                code_configuration=agentcore.CfnRuntime.CodeConfigurationProperty(
                    code=agentcore.CfnRuntime.CodeProperty(
                        s3=agentcore.CfnRuntime.S3LocationProperty(bucket=agent_code.s3_bucket_name, prefix=agent_code.s3_object_key)),
                    entry_point=["main.py"],
                    runtime="PYTHON_3_12",
                )),
            network_configuration=agentcore.CfnRuntime.NetworkConfigurationProperty(network_mode="PUBLIC"),
            protocol_configuration="HTTP",
            environment_variables={"RUN_STATE_TABLE": table.table_name, "REFERENCE_BUCKET": bucket.bucket_name,
                                   "AGENT_MODEL_ID": model_id},
        )

        # ---------------------------------------------------------- event queue and Lambda router
        dlq = sqs.Queue(self, "EventDLQ", fifo=True, encryption=sqs.QueueEncryption.SQS_MANAGED,
                        enforce_ssl=True, retention_period=Duration.days(4))
        queue = sqs.Queue(
            self, "EventQueue", fifo=True, encryption=sqs.QueueEncryption.SQS_MANAGED, enforce_ssl=True,
            visibility_timeout=Duration.minutes(90),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=2),
        )
        router = lambda_.Function(
            self, "Router",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="cloud.lambda_router.handler",
            code=lambda_.Code.from_asset(str(BUILD / "router.zip")),
            timeout=Duration.minutes(15),
            memory_size=1024,
            environment={
                "RUN_STATE_TABLE": table.table_name,
                "REFERENCE_BUCKET": bucket.bucket_name,
                "DECIDER_SAGEMAKER_ENDPOINT": decider_endpoint,
                "AGENT_RUNTIME_ARN": runtime.attr_agent_runtime_arn,
            },
        )
        router.add_event_source(sources.SqsEventSource(queue, batch_size=1))
        for q in (queue, dlq):
            skip_checks(q, CKV_AWS_27="Encrypted with SQS managed server-side encryption (SSE-SQS).")
        table.grant_read_write_data(router)
        bucket.grant_read(router, "reference/*")
        router.add_to_role_policy(iam.PolicyStatement(
            actions=["sagemaker:InvokeEndpoint"],
            resources=[f"arn:aws:sagemaker:{self.region}:{self.account}:endpoint/{decider_endpoint}"],
        ))
        router.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:InvokeAgentRuntime"],
            resources=[runtime.attr_agent_runtime_arn, f"{runtime.attr_agent_runtime_arn}/*"],
        ))

        # Every Lambda function in the stack, including the ones the AWS CDK adds for the S3 seed and clean-up.
        for function in [c for c in self.node.find_all()
                         if isinstance(c, cdk.CfnResource) and c.cfn_resource_type == "AWS::Lambda::Function"]:
            skip_checks(
                function,
                CKV_AWS_115="Concurrency is bounded by the FIFO queue (one message group per run); no reserved concurrency needed.",
                CKV_AWS_116="The router's failed messages go to the SQS dead-letter queue; the other functions are AWS CDK deploy helpers.",
                CKV_AWS_117="Calls only AWS service APIs over TLS with IAM; no VPC resources to reach.",
                CKV_AWS_173="Environment variables hold resource names only, no secrets; encrypted at rest by Lambda.",
            )

        for name, value in {
            "EventQueueUrl": queue.queue_url, "RunStateTableName": table.table_name,
            "ReferenceBucketName": bucket.bucket_name, "AgentRuntimeArn": runtime.attr_agent_runtime_arn,
            "RouterFunctionName": router.function_name, "DeciderEndpointName": decider_endpoint,
        }.items():
            cdk.CfnOutput(self, name, value=value)


app = cdk.App()
# CASCADE_STACK lets a second copy (for example a test) deploy next to the default stack.
CascadeStack(app, os.environ.get("CASCADE_STACK", DEFAULT_STACK))
app.synth()
