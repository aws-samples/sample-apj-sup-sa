# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Topic watches search only the digest's window (code review 4ff7d95d #2): the nearest records of all time must
not crowd out a new one."""

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.graph.model import Node
from insights_radar.graph.opensearch import OpenSearchIndex
from insights_radar.graph.registry import NodeType
from insights_radar.graph.search import InMemoryVectorIndex
from insights_radar.insights import topics as topics_mod
from insights_radar.insights.topics import TopicMatcher


def test_opensearch_puts_the_window_into_a_date_range() -> None:
    got = OpenSearchIndex._filters({"type": {"$in": ["signal"]}, "updated_at": {"$gt": "2026-12-01T00:00:00Z"}})
    assert got == [
        {"terms": {"type": ["signal"]}},
        {"range": {"updated_at": {"gt": "2026-12-01T00:00:00Z"}}},
    ]


@pytest.mark.parametrize("cond", [{"$gte": "x"}, {"$gt": "x", "$lt": "y"}, "2026-12-01"])
def test_opensearch_refuses_any_other_date_condition(cond: Any) -> None:
    with pytest.raises(ValueError, match="cannot filter on updated_at"):
        OpenSearchIndex._filters({"updated_at": cond})


@pytest.mark.parametrize(
    ("value", "kept"),
    [("2026-12-02T00:00:00Z", True), ("2026-12-01T00:00:00Z", False), ("2026-11-30T00:00:00Z", False), (None, False)],
)
def test_the_memory_index_keeps_only_records_after_the_cut(value: str | None, kept: bool) -> None:
    assert InMemoryVectorIndex._matches({"updated_at": value}, {"updated_at": {"$gt": "2026-12-01T00:00:00Z"}}) is kept


class _Graph:
    def __init__(self, nodes: dict[str, Node]) -> None:
        self.nodes = nodes

    def get_many(self, ids: list[str]) -> dict[str, Node]:
        return {i: self.nodes[i] for i in ids if i in self.nodes}


class _Embedder:
    model_id = "fake"
    dimensions = 2

    def embed(self, text: str) -> list[float]:
        return [1.0, 0.0]


def test_a_new_record_is_found_however_many_older_ones_are_nearer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(topics_mod, "CANDIDATES", 3)
    index = InMemoryVectorIndex()
    nodes: dict[str, Node] = {}
    for i in range(5):  # five old records, all nearer the topic than the new one
        n = Node(id=f"signal/old{i}", type=NodeType.SIGNAL, title=f"old {i}", updated_at="2026-11-01T00:00:00Z")
        nodes[n.id] = n
        index.put(n.id, [1.0, 0.0], {"type": "signal", "updated_at": n.updated_at})
    new = Node(id="signal/new", type=NodeType.SIGNAL, title="new", updated_at="2026-12-05T00:00:00Z")
    nodes[new.id] = new
    index.put(new.id, [0.8, 0.6], {"type": "signal", "updated_at": new.updated_at})
    matcher = TopicMatcher(_Graph(nodes), index, _Embedder())  # type: ignore[arg-type]
    found = matcher.matches(
        "x",
        0.5,
        [NodeType.SIGNAL],
        after="2026-12-01T00:00:00Z",
        until="2026-12-10T00:00:00Z",
        hidden=lambda n: False,
    )
    assert [m.node.id for m in found] == ["signal/new"]
