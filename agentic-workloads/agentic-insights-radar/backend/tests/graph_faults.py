# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Ways for tests to put the graph in states the repository never writes itself, and to make one of its
queries fail: a node gone without its name key, a merge that died after its claim, a busy Neptune."""

from __future__ import annotations

from typing import Any

from insights_radar.core.errors import ServiceUnavailableError
from insights_radar.core.names import NameNormalizer
from insights_radar.graph.registry import NodeType


def drop_node(cypher: Any, node_id: str) -> None:
    """The node vertex and its edges go, nothing else: as if a delete stopped after its first step."""
    cypher.run("MATCH (n:V:Node {`~id`: $id}) DETACH DELETE n", {"id": node_id})


def put_key(cypher: Any, node_type: NodeType, name: str, node_id: str) -> None:
    """A name key for ``name`` that resolves to ``node_id`` (which need not exist)."""
    key = f"K#{node_type.value}#{NameNormalizer.key(name)}"
    cypher.run("MERGE (k:V:NameKey {`~id`: $k}) SET k.key = $k, k.node_id = $n", {"k": key, "n": node_id})


def set_flags(cypher: Any, node_id: str, **flags: Any) -> None:
    cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n += $f", {"id": node_id, "f": flags})


def hold(cypher: Any, duplicate_id: str, into_id: str) -> None:
    """A merge of ``duplicate_id`` into ``into_id`` that died right after its claim."""
    set_flags(cypher, duplicate_id, merge_into=into_id, deleting=True)


class Faulty:
    """A ``CypherClient`` that fails every query containing ``match`` (``times`` of them, or all) with ``error``,
    and runs the rest on ``inner``."""

    def __init__(self, inner: Any, match: str, error: Exception | None = None, times: int | None = None) -> None:
        self.inner = inner
        self.match = match
        self.error = error or ServiceUnavailableError("the graph is busy; retry")
        self.times = times
        self.failed = 0

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if self.match in query and (self.times is None or self.failed < self.times):
            self.failed += 1
            raise self.error
        result: list[dict[str, Any]] = self.inner.run(query, params)
        return result
