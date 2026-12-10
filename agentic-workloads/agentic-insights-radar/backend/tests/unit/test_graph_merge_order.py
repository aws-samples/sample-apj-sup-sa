# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A merge that moves an edge the kept entity already has makes no second edge, whichever way the edge
points and whatever order the moves run in (code review r73, r74)."""

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.graph.model import Node
from insights_radar.graph.registry import EdgeType, NodeType
from insights_radar.graph.repository import GraphRepository


@pytest.fixture
def repo(cypher: Any, clock: FixedClock) -> GraphRepository:
    return GraphRepository(cypher, clock)


@pytest.mark.parametrize("existing_last", [True, False])
def test_an_edge_the_kept_entity_already_has_is_made_once(
    repo: GraphRepository, monkeypatch: pytest.MonkeyPatch, existing_last: bool
) -> None:
    def org(title: str) -> Node:
        return repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"{title} {existing_last}"), "u")[0]

    dup, kept, shared, only = org("Order Dup"), org("Order Kept"), org("Order Shared"), org("Order Only")
    repo.link(dup.id, EdgeType.PARTNERS_WITH, shared.id, "u")
    repo.link(kept.id, EdgeType.PARTNERS_WITH, shared.id, "u")  # the kept entity has this one already
    repo.link(only.id, EdgeType.PARTNERS_WITH, dup.id, "u")
    plan = repo._merge_plan

    def ordered(*a: Any, **kw: Any) -> Any:
        report, moves, others = plan(*a, **kw)
        moves = sorted(moves, key=lambda m: (m[0].target == shared.id) == existing_last)
        return report, moves, others

    monkeypatch.setattr(repo, "_merge_plan", ordered)
    report = repo.merge_entity(dup.id, kept.id, "u", apply=True)
    assert report["applied"] and not report["dropped"] and report["moved"] == 2
    assert report["edges"] == report["moved"] + len(report["dropped"]) + len(report["redirected"])
    edges = repo.edges(kept.id, limit=None)
    assert [e.target for e in edges].count(shared.id) == 1 and len(edges) == 2
    assert repo.get(kept.id).degree == 2
