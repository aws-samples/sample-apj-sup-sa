# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The network and the knowledge graph: a dedicated VPC and an Amazon Neptune Serverless cluster.

Same shape as the internal radar's NeptuneStack: Neptune Database (openCypher) is the graph's system
of record, IAM authentication only, private subnets, and a cluster security group that admits port
8182 from one client security group and nothing else. The data-plane Lambdas attach to the client
group; the OpenSearch Serverless VPC endpoint shares it (HTTPS within the group).
"""

from __future__ import annotations

from aws_cdk import Aws, CfnOutput, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_logs as logs
from aws_cdk import aws_neptune as neptune
from cdk_nag import NagPackSuppression, NagSuppressions
from constructs import Construct

from insights_radar_infra.config import DeployConfig

NEPTUNE_PORT = 8182
# 1 NCU is about 2 GiB. The ceiling is the internal radar's dev ceiling and covers whole-graph
# traversals (its 2026-07 OOM came from a provisioned class that silently ignored the serverless
# range). The floor is half the internal radar's dev floor of 2 NCU, so an idle deployment costs
# less (docs/cost-estimate.md prices it); the cluster scales up in 0.5 NCU steps under load.
MIN_NCU = 1.0
MAX_NCU = 16.0
ENGINE_VERSION = "1.4.5.1"


VPC_ACCESS = "service-role/AWSLambdaVPCAccessExecutionRole"


def vpc_function_role(scope: Construct, cid: str, description: str) -> iam.Role:
    """A Lambda role for a function in the VPC. Lambda checks at create time that the role may create the
    function's network interfaces, and CDK adds that grant only to roles it makes itself, so a VPC
    function with its own role failed to deploy. The AWS managed policy is on the role resource, so it
    is there before the function is created."""
    role = iam.Role(
        scope,
        cid,
        assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        description=description,
        managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(VPC_ACCESS)],
    )
    NagSuppressions.add_resource_suppressions(
        role,
        [
            NagPackSuppression(
                id="AwsSolutions-IAM4",
                reason="AWSLambdaVPCAccessExecutionRole: the network-interface actions Lambda needs to run the "
                "function in the VPC (Describe actions take no resource, the rest are on interfaces Lambda creates).",
                applies_to=[
                    f"Policy::arn:<AWS::Partition>:iam::aws:policy/{VPC_ACCESS}"
                ],
            )
        ],
    )
    return role


class Graph(Construct):
    def __init__(
        self, scope: Construct, cid: str, config: DeployConfig, key: kms.IKey
    ) -> None:
        super().__init__(scope, cid)
        # As data.py: a failed first deployment still cleans up, so a retry does not collide.
        removal = (
            RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE
            if config.retain_data
            else RemovalPolicy.DESTROY
        )

        flow_logs = logs.LogGroup(
            self,
            "FlowLogs",
            encryption_key=key,
            retention=logs.RetentionDays.ONE_YEAR,
            removal_policy=removal,
        )
        # Private subnets with one NAT gateway for egress (the internal radar's staging shape). The
        # agents run on AgentCore's own network, not in this VPC.
        self.vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=1,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public", subnet_type=ec2.SubnetType.PUBLIC, cidr_mask=24
                ),
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=22,
                ),
            ],
            flow_logs={
                "all": ec2.FlowLogOptions(
                    destination=ec2.FlowLogDestination.to_cloud_watch_logs(flow_logs),
                    traffic_type=ec2.FlowLogTrafficType.ALL,
                )
            },
            restrict_default_security_group=True,
        )
        # Free gateway endpoints: DynamoDB and S3 traffic stays off the NAT gateway.
        self.vpc.add_gateway_endpoint(
            "DynamoDb", service=ec2.GatewayVpcEndpointAwsService.DYNAMODB
        )
        self.vpc.add_gateway_endpoint("S3", service=ec2.GatewayVpcEndpointAwsService.S3)
        self.subnets = ec2.SubnetSelection(
            subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
        )

        self.client_sg = ec2.SecurityGroup(
            self,
            "ClientSg",
            vpc=self.vpc,
            description="Neptune and OpenSearch clients (data-plane Lambdas)",
            allow_all_outbound=True,  # AWS service endpoints over the NAT gateway
        )
        self.client_sg.add_ingress_rule(
            self.client_sg,
            ec2.Port.tcp(443),
            "OpenSearch Serverless VPC endpoint, from clients in this group",
        )
        cluster_sg = ec2.SecurityGroup(
            self,
            "ClusterSg",
            vpc=self.vpc,
            description="Neptune cluster",
            allow_all_outbound=False,  # Neptune initiates nothing
        )
        cluster_sg.add_ingress_rule(
            self.client_sg,
            ec2.Port.tcp(NEPTUNE_PORT),
            "Neptune from the client group only",
        )

        subnet_group = neptune.CfnDBSubnetGroup(
            self,
            "Subnets",
            db_subnet_group_description="Agentic Insights Radar graph",
            subnet_ids=self.vpc.select_subnets(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
            ).subnet_ids,
        )
        self.cluster = neptune.CfnDBCluster(
            self,
            "Cluster",
            engine_version=ENGINE_VERSION,
            db_subnet_group_name=subnet_group.ref,
            vpc_security_group_ids=[cluster_sg.security_group_id],
            iam_auth_enabled=True,
            storage_encrypted=True,
            kms_key_id=key.key_arn,
            backup_retention_period=7,
            deletion_protection=config.protect,
            enable_cloudwatch_logs_exports=["audit"],
            serverless_scaling_configuration=neptune.CfnDBCluster.ServerlessScalingConfigurationProperty(
                min_capacity=MIN_NCU, max_capacity=MAX_NCU
            ),
            copy_tags_to_snapshot=True,
        )
        self.cluster.apply_removal_policy(
            RemovalPolicy.SNAPSHOT if config.retain_data else RemovalPolicy.DESTROY
        )
        writer = neptune.CfnDBInstance(
            self,
            "Writer",
            db_instance_class="db.serverless",
            db_cluster_identifier=self.cluster.ref,
            auto_minor_version_upgrade=True,
        )
        writer.node.add_dependency(self.cluster)
        writer.apply_removal_policy(RemovalPolicy.DESTROY)

        self.endpoint = self.cluster.attr_endpoint
        self.port = str(NEPTUNE_PORT)
        self.resource_id = self.cluster.attr_cluster_resource_id
        self.cluster_arn = f"arn:{Aws.PARTITION}:rds:{Aws.REGION}:{Aws.ACCOUNT_ID}:cluster:{self.cluster.ref}"
        # neptune-db:* actions are scoped to this cluster's resource id.
        self.data_arn = f"arn:{Aws.PARTITION}:neptune-db:{Aws.REGION}:{Aws.ACCOUNT_ID}:{self.resource_id}/*"
        self.writer = writer

        CfnOutput(self, "NeptuneEndpoint", value=self.endpoint)
        CfnOutput(self, "VpcId", value=self.vpc.vpc_id)
