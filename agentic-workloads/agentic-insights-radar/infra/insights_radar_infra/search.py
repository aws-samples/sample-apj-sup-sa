# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Search: one Amazon OpenSearch Serverless VECTORSEARCH collection, reachable only through a VPC endpoint.

Same shape as the internal radar's SearchStack: an encryption policy, a managed VPC endpoint, a
network policy that admits that endpoint only, and a data access policy that names each consumer
role. Two indexes live in the collection:

* ``nodes``: the knowledge graph, hybrid (BM25 text fields plus a k-NN vector), written by the sync
  Lambda from the Neptune change outbox;
* ``knowledge``: the Bedrock knowledge base over product documents. Bedrock reaches the private
  collection as a service (``SourceServices``), not through the internet.

Both indexes are created by a custom resource before the knowledge base, because Bedrock refuses a
knowledge base whose index does not exist yet.
"""

from __future__ import annotations

import json

from aws_cdk import Aws, CustomResource, Duration, RemovalPolicy
from aws_cdk import aws_bedrock as bedrock
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_opensearchserverless as aoss
from aws_cdk import aws_s3 as s3
from constructs import Construct

from insights_radar_infra.graph import vpc_function_role

EMBED_DIMENSIONS = 1024
GRAPH_INDEX = "nodes"
KB_INDEX = "knowledge"
DOCS_PREFIX = "docs/"
KB_VECTOR_FIELD = "embedding"
KB_TEXT_FIELD = "AMAZON_BEDROCK_TEXT_CHUNK"
KB_METADATA_FIELD = "AMAZON_BEDROCK_METADATA"

_KNN = {
    "type": "knn_vector",
    "dimension": EMBED_DIMENSIONS,
    "method": {
        "engine": "faiss",
        "name": "hnsw",
        "space_type": "cosinesimil",
        "parameters": {"m": 16, "ef_construction": 128},
    },
}
_TEXT = {"type": "text", "analyzer": "english"}

GRAPH_MAPPING = {
    "settings": {"index.knn": True},
    "mappings": {
        "properties": {
            "node_id": {"type": "keyword"},
            "type": {"type": "keyword"},
            "insight_kind": {"type": "keyword"},
            "module": {"type": "keyword"},
            "private": {"type": "boolean"},
            "created_by": {"type": "keyword"},
            "title": {
                **_TEXT,
                "fields": {"raw": {"type": "keyword", "ignore_above": 256}},
            },
            "aliases": _TEXT,
            "summary": _TEXT,
            "description": _TEXT,
            "concat_text": _TEXT,
            "created_at": {"type": "date"},
            "updated_at": {"type": "date"},
            # Written by each put, sorted on by settle to keep a node's newest document (code review 72418f2 #4).
            "indexed_at": {"type": "long"},
            "embedding": _KNN,
            "embedding_model": {"type": "keyword"},
            # The digest of the model and text the vector came from: an unchanged one reuses the stored vector
            # (the internal radar's re-embed gate). Added to a live index by the mapping update below.
            "embedding_input": {"type": "keyword"},
        }
    },
}
KB_MAPPING = {
    "settings": {"index.knn": True},
    "mappings": {
        "properties": {
            KB_VECTOR_FIELD: _KNN,
            KB_TEXT_FIELD: {"type": "text"},
            KB_METADATA_FIELD: {"type": "text", "index": False},
            "product_id": {"type": "keyword"},
        }
    },
}

# Creates (never deletes) the two indexes, signing with the function's own role. The standard
# library and botocore only, so the code can stay inline.
_INDEX_HANDLER = """
import hashlib, json, os, time, urllib.request, urllib.error
import boto3
import cfnresponse
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

def _call(method, url, body=None):
    session = boto3.Session()
    # OpenSearch Serverless refuses (403) a signed request without the payload hash header.
    headers = {"Content-Type": "application/json", "X-Amz-Content-SHA256": hashlib.sha256(body or b"").hexdigest()}
    req = AWSRequest(method=method, url=url, data=body, headers=headers)
    SigV4Auth(session.get_credentials(), "aoss", os.environ["AWS_REGION"]).add_auth(req)
    r = urllib.request.Request(url, data=body, method=method, headers=dict(req.headers))
    try:
        with urllib.request.urlopen(r, timeout=30) as res:
            return res.status
    except urllib.error.HTTPError as err:
        return err.code

WAIT = 720  # seconds: a new access policy can take over 5 min to reach a new collection (airup attempt 6: 401 throughout)

def _ready(method, url, body, deadline):
    # The call's status, retried while the collection still refuses the new access policy.
    while True:
        status = _call(method, url, body)
        print(json.dumps({"call": method, "path": url.rsplit("/", 1)[-1], "status": status}))
        if status not in (401, 403) or time.monotonic() >= deadline:
            return status
        time.sleep(15)

SETTLE = 60  # seconds: a new index answers its creator at once but reaches other readers (Bedrock) later

def _create(props, old=None):
    endpoint = props["Endpoint"]
    deadline = time.monotonic() + WAIT
    created = False
    before = json.loads(old["Indexes"]) if old and "Indexes" in old else {}
    for name, body in json.loads(props["Indexes"]).items():
        url = f"{endpoint}/{name}"
        if _ready("HEAD", url, None, deadline) == 200:
            # An index that exists keeps its data; a mapping this release changed is added to it, and a change
            # OpenSearch cannot apply fails the deploy rather than being skipped (code review 4c23187 #6).
            if name in before and before[name].get("settings") != body.get("settings"):
                # Index settings (knn, shards, analysis) mostly cannot change on a live index, and they are not
                # applied here (code review 8265409 #5). Logged, not failed: a rollback sends the old settings as
                # new and would fail the same way, leaving the stack in UPDATE_ROLLBACK_FAILED (code review
                # 7605021 #1).
                print(json.dumps({"warning": "index settings changed; they apply only to a new index", "index": name}))
            if name in before and before[name] != body and body.get("mappings"):
                status = _ready("PUT", f"{url}/_mapping", json.dumps(body["mappings"]).encode(), deadline)
                if status != 200:
                    raise RuntimeError(f"update the mapping of index {name}: HTTP {status}")
            continue
        status = _ready("PUT", url, json.dumps(body).encode(), deadline)
        if status not in (200, 201):
            raise RuntimeError(f"create index {name}: HTTP {status}")
        created = True
    if created:  # else Bedrock's check of the new knowledge base finds "no such index" (404)
        time.sleep(SETTLE)
    return endpoint

def on_event(event, context):
    physical = event.get("PhysicalResourceId", "indexes")
    try:
        if event["RequestType"] != "Delete":  # the indexes go with the collection
            physical = _create(event["ResourceProperties"], event.get("OldResourceProperties"))
        cfnresponse.send(event, context, cfnresponse.SUCCESS, {}, physical)
    except Exception as err:  # CloudFormation must hear back, or it waits an hour
        cfnresponse.send(event, context, cfnresponse.FAILED, {"Error": str(err)[:200]}, physical)
"""


class Search(Construct):
    def __init__(
        self,
        scope: Construct,
        cid: str,
        prefix: str,
        key: kms.Key,
        assets: s3.Bucket,
        vpc: ec2.IVpc,
        subnets: ec2.SubnetSelection,
        client_sg: ec2.ISecurityGroup,
        removal: RemovalPolicy = RemovalPolicy.DESTROY,
    ) -> None:
        """``removal`` is the data removal policy, for the index creator's log group."""
        super().__init__(scope, cid)
        region, account = Aws.REGION, Aws.ACCOUNT_ID
        self.embed_model_arn = f"arn:{Aws.PARTITION}:bedrock:{region}::foundation-model/amazon.titan-embed-text-v2:0"
        name = f"{prefix}-search"[:32]
        self.collection_name = name
        self._readers: list[str] = []
        self.access: aoss.CfnAccessPolicy | None = None
        self._writers: list[str] = []
        self._kb_writers: list[
            str
        ] = []  # the knowledge base: its own index only, never the graph's

        enc = aoss.CfnSecurityPolicy(
            self,
            "Encryption",
            name=f"{name}-enc"[:32],
            type="encryption",
            description=f"Encryption for {name}: the deployment's data key",
            policy=json.dumps(
                {
                    "Rules": [
                        {
                            "ResourceType": "collection",
                            "Resource": [f"collection/{name}"],
                        }
                    ],
                    "AWSOwnedKey": False,
                    "KmsARN": key.key_arn,
                }
            ),
        )
        vpce = aoss.CfnVpcEndpoint(
            self,
            "Endpoint",
            name=f"{name}-vpce"[:32],
            vpc_id=vpc.vpc_id,
            subnet_ids=vpc.select_subnets(subnet_type=subnets.subnet_type).subnet_ids,
            security_group_ids=[client_sg.security_group_id],
        )
        net = aoss.CfnSecurityPolicy(
            self,
            "Network",
            name=f"{name}-net"[:32],
            type="network",
            description=f"{name}: the VPC endpoint and Bedrock only, never the internet",
            policy=json.dumps(
                [
                    {
                        "Rules": [
                            {
                                "ResourceType": "collection",
                                "Resource": [f"collection/{name}"],
                            }
                        ],
                        "AllowFromPublic": False,
                        "SourceVPCEs": [vpce.ref],
                        "SourceServices": ["bedrock.amazonaws.com"],
                    }
                ]
            ),
        )
        self.collection = aoss.CfnCollection(
            self,
            "Collection",
            name=name,
            type="VECTORSEARCH",
            description="Agentic Insights Radar graph and product-document search",
            standby_replicas="DISABLED",  # halves the OCU floor; the internal radar's dev/staging choice
        )
        self.collection.node.add_dependency(enc)
        self.collection.node.add_dependency(net)
        self.collection.node.add_dependency(vpce)
        self.endpoint = self.collection.attr_collection_endpoint
        self.collection_arn = self.collection.attr_arn

        kb_role = iam.Role(
            self,
            "KnowledgeBaseRole",
            assumed_by=iam.ServicePrincipal(
                "bedrock.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:{Aws.PARTITION}:bedrock:{region}:{account}:knowledge-base/*"
                    },
                },
            ),
            description="Bedrock knowledge base: read product documents, embed, write vectors",
        )
        kb_role.add_to_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"], resources=[self.embed_model_arn]
            )
        )
        kb_role.add_to_policy(self._data_plane())
        kb_role.add_to_policy(
            iam.PolicyStatement(
                actions=["s3:ListBucket"],
                resources=[assets.bucket_arn],
                conditions={"StringLike": {"s3:prefix": [f"{DOCS_PREFIX}*"]}},
            )
        )
        kb_role.add_to_policy(
            iam.PolicyStatement(
                actions=["s3:GetObject"],
                resources=[assets.arn_for_objects(f"{DOCS_PREFIX}*")],
            )
        )
        key.grant_encrypt_decrypt(kb_role)
        self._kb_writers.append(kb_role.role_arn)

        index_logs = logs.LogGroup(
            self,
            "IndexCreatorLogs",
            encryption_key=key,
            retention=logs.RetentionDays.ONE_YEAR,
            removal_policy=removal,
        )
        index_role = vpc_function_role(
            self, "IndexCreatorRole", "Creates the search indexes (deploy time only)"
        )
        index_role.add_to_policy(
            iam.PolicyStatement(
                actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                resources=[index_logs.log_group_arn],
            )
        )
        index_fn = lambda_.Function(
            self,
            "IndexCreator",
            role=index_role,
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler="index.on_event",
            code=lambda_.Code.from_inline(_INDEX_HANDLER),
            timeout=Duration.minutes(
                15
            ),  # WAIT for the access policy, then the creates and the settle
            vpc=vpc,
            vpc_subnets=subnets,
            security_groups=[client_sg],
            description="Creates the search indexes before the knowledge base",
            log_group=index_logs,
        )
        index_fn.add_to_role_policy(self._data_plane())
        self._admins = [index_fn.role.role_arn] if index_fn.role else []
        # The function is the custom resource's handler itself (cfnresponse), so no provider framework
        # with its own broad role is needed.
        indexes = CustomResource(
            self,
            "Indexes",
            service_token=index_fn.function_arn,
            properties={
                "Endpoint": self.endpoint,
                "Indexes": json.dumps(
                    {GRAPH_INDEX: GRAPH_MAPPING, KB_INDEX: KB_MAPPING}
                ),
            },
        )
        indexes.node.add_dependency(self.collection)
        self.indexes = indexes

        self.knowledge_base = bedrock.CfnKnowledgeBase(
            self,
            "KnowledgeBase",
            # Not "<prefix>-products": 1.0's knowledge base (S3 Vectors) keeps that name until the
            # upgrade replaces it, and Bedrock refuses (409) a second knowledge base with the same name.
            name=f"{prefix}-products-search",
            description="Product documentation (web crawl per product) and uploaded internal documents",
            role_arn=kb_role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="VECTOR",
                vector_knowledge_base_configuration=bedrock.CfnKnowledgeBase.VectorKnowledgeBaseConfigurationProperty(
                    embedding_model_arn=self.embed_model_arn,
                    embedding_model_configuration=bedrock.CfnKnowledgeBase.EmbeddingModelConfigurationProperty(
                        bedrock_embedding_model_configuration=bedrock.CfnKnowledgeBase.BedrockEmbeddingModelConfigurationProperty(
                            dimensions=EMBED_DIMENSIONS, embedding_data_type="FLOAT32"
                        )
                    ),
                ),
            ),
            storage_configuration=bedrock.CfnKnowledgeBase.StorageConfigurationProperty(
                type="OPENSEARCH_SERVERLESS",
                opensearch_serverless_configuration=bedrock.CfnKnowledgeBase.OpenSearchServerlessConfigurationProperty(
                    collection_arn=self.collection_arn,
                    vector_index_name=KB_INDEX,
                    field_mapping=bedrock.CfnKnowledgeBase.OpenSearchServerlessFieldMappingProperty(
                        vector_field=KB_VECTOR_FIELD,
                        text_field=KB_TEXT_FIELD,
                        metadata_field=KB_METADATA_FIELD,
                    ),
                ),
            ),
        )
        self.knowledge_base.node.add_dependency(kb_role, indexes)
        self.documents = bedrock.CfnDataSource(
            self,
            "Documents",
            name="uploaded-documents",
            knowledge_base_id=self.knowledge_base.attr_knowledge_base_id,
            description="Documents uploaded per product, tagged with product_id metadata sidecars",
            data_deletion_policy="DELETE",
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="S3",
                s3_configuration=bedrock.CfnDataSource.S3DataSourceConfigurationProperty(
                    bucket_arn=assets.bucket_arn, inclusion_prefixes=[DOCS_PREFIX]
                ),
            ),
            server_side_encryption_configuration=bedrock.CfnDataSource.ServerSideEncryptionConfigurationProperty(
                kms_key_arn=key.key_arn
            ),
            vector_ingestion_configuration=bedrock.CfnDataSource.VectorIngestionConfigurationProperty(
                chunking_configuration=bedrock.CfnDataSource.ChunkingConfigurationProperty(
                    chunking_strategy="FIXED_SIZE",
                    fixed_size_chunking_configuration=bedrock.CfnDataSource.FixedSizeChunkingConfigurationProperty(
                        max_tokens=512, overlap_percentage=15
                    ),
                )
            ),
        )
        self.kb_id = self.knowledge_base.attr_knowledge_base_id
        self.kb_arn = self.knowledge_base.attr_knowledge_base_arn
        self.documents_source_id = self.documents.attr_data_source_id

    def seal(self) -> None:
        """Write the data access policy, once every consumer has been granted (``grant_read``, ``grant_write``).

        Called by the stack after the backend is built. The index custom resource waits for it, so the
        indexes are created only once the creator's role is in the policy.
        """
        if self.access is not None:
            raise RuntimeError("search access is already sealed")
        self.access = aoss.CfnAccessPolicy(
            self,
            "DataAccess",
            name=f"{self.collection_name}-acc"[:32],
            type="data",
            description=f"Data access for {self.collection_name}: each consumer role by name",
            policy=self._access_policy(),
        )
        self.indexes.node.add_dependency(self.access)

    def _access_policy(self) -> str:
        coll = [f"collection/{self.collection_name}"]
        idx = [f"index/{self.collection_name}/*"]
        rules: list[dict[str, object]] = [
            {
                "Rules": [
                    {
                        "ResourceType": "index",
                        "Resource": idx,
                        "Permission": [
                            "aoss:CreateIndex",
                            "aoss:UpdateIndex",
                            "aoss:DescribeIndex",
                            "aoss:ReadDocument",
                            "aoss:WriteDocument",
                        ],
                    },
                    {
                        "ResourceType": "collection",
                        "Resource": coll,
                        "Permission": [
                            "aoss:CreateCollectionItems",
                            "aoss:DescribeCollectionItems",
                        ],
                    },
                ],
                "Principal": self._admins,
            }
        ]
        if self._writers:
            # The indexing functions write the graph's index only: the knowledge base's chunks are written by
            # Bedrock's own role, and the indexes are made by the index creator above (code review 72418f2 #3).
            rules.append(
                {
                    "Rules": [
                        {
                            "ResourceType": "index",
                            "Resource": [f"index/{self.collection_name}/{GRAPH_INDEX}"],
                            "Permission": [
                                "aoss:DescribeIndex",
                                "aoss:ReadDocument",
                                "aoss:WriteDocument",
                            ],
                        },
                        {
                            "ResourceType": "collection",
                            "Resource": coll,
                            "Permission": ["aoss:DescribeCollectionItems"],
                        },
                    ],
                    "Principal": self._writers,
                }
            )
        rules.append(
            {
                "Rules": [
                    {
                        "ResourceType": "index",
                        "Resource": [f"index/{self.collection_name}/{KB_INDEX}"],
                        "Permission": [
                            "aoss:UpdateIndex",
                            "aoss:DescribeIndex",
                            "aoss:ReadDocument",
                            "aoss:WriteDocument",
                        ],
                    },
                    {
                        "ResourceType": "collection",
                        "Resource": coll,
                        "Permission": ["aoss:DescribeCollectionItems"],
                    },
                ],
                "Principal": self._kb_writers,
            }
        )
        if self._readers:
            rules.append(
                {
                    "Rules": [
                        {
                            # The graph's index only: the knowledge base is read through Bedrock, by its own
                            # role (security review 1af13d3, as the security matrix says).
                            "ResourceType": "index",
                            "Resource": [f"index/{self.collection_name}/{GRAPH_INDEX}"],
                            "Permission": ["aoss:DescribeIndex", "aoss:ReadDocument"],
                        },
                        {
                            "ResourceType": "collection",
                            "Resource": coll,
                            "Permission": ["aoss:DescribeCollectionItems"],
                        },
                    ],
                    "Principal": self._readers,
                }
            )
        return json.dumps(rules)

    def _data_plane(self) -> iam.PolicyStatement:
        """The IAM half of a collection grant: aoss:APIAccessAll on this collection only.

        OpenSearch Serverless has no finer IAM action for its data plane. IAM only lets a principal
        reach the collection's endpoint; what it may do there (ReadDocument, WriteDocument,
        CreateIndex) is set per principal by the data access policy above (_readers, _writers,
        _kb_writers, _admins). See "Data access policies versus IAM policies" in the OpenSearch Serverless guide.
        """
        return iam.PolicyStatement(
            actions=["aoss:APIAccessAll"], resources=[self.collection_arn]
        )

    def grant_read(self, fn: lambda_.Function) -> None:
        """Query the indexes (the API, the agent tools)."""
        if fn.role is None:
            raise ValueError("function has no role")
        fn.add_to_role_policy(self._data_plane())
        self._readers.append(fn.role.role_arn)

    def grant_write(self, fn: lambda_.Function) -> None:
        """Index and delete documents (the sync Lambda, the reindex)."""
        if fn.role is None:
            raise ValueError("function has no role")
        fn.add_to_role_policy(self._data_plane())
        self._writers.append(fn.role.role_arn)
