# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Error paths of the graph delete queue that the integration tests do not reach: errors other than a lost
condition are raised, a queue item that keeps changing is refused, and a sweep leaves a node it cannot take
apart now for the next sweep."""

from __future__ import annotations

import logging
import time
from typing import Any

import pytest
from botocore.exceptions import ClientError

from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import ConflictError, NotFoundError
from insights_radar.graph.model import Edge, Node
from insights_radar.graph.moderation import MAX_DELETE_EDGES, NodeRemoval
from insights_radar.graph.registry import EdgeType, NodeType


def _err(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "op")


LOST = "ConditionalCheckFailedException"


class _Ops:
    """A queue table whose writes fail with the codes given, in order (None: the write succeeds)."""

    def __init__(self, put: list[str | None] | None = None, update: list[str | None] | None = None) -> None:
        self.put = list(put or [])
        self.update = list(update or [])
        self.items: dict[str, dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []

    @staticmethod
    def _next(codes: list[str | None]) -> None:
        code = codes.pop(0) if codes else None
        if code:
            raise _err(code)

    def put_item(self, **kw: Any) -> None:
        self._next(self.put)
        self.items[kw["Item"]["sk"]] = kw["Item"]

    def update_item(self, **kw: Any) -> None:
        self.updates.append(kw)
        self._next(self.update)

    def get_item(self, **kw: Any) -> dict[str, Any]:
        return {}  # never there when read: the item keeps going between the writes

    def delete_item(self, **kw: Any) -> None:
        self.items.pop(kw["Key"]["sk"], None)


class _Graph:
    def __init__(self, node: Node, *, flag: Exception | None = None, deleting: bool = True) -> None:
        self.node = node
        self.flag = flag
        self.deleting = deleting
        self.drafts: list[Edge] = []
        self.get_error: dict[str, Exception] = {}
        self.read: list[str] = []

    def mark_deleting(self, node_id: str) -> None:
        if self.flag is not None:
            raise self.flag

    def is_deleting(self, node_id: str) -> bool:
        return self.deleting

    def get(self, node_id: str) -> Node:
        self.read.append(node_id)
        if node_id in self.get_error:
            raise self.get_error[node_id]
        if node_id == self.node.id:
            return self.node
        return Node(id=node_id, type=NodeType.CONTENT_DRAFT, title="draft")

    def edges(self, node_id: str, **kw: Any) -> list[Edge]:
        return list(self.drafts)


def _removal(graph: _Graph, ops: _Ops, clock: FixedClock) -> NodeRemoval:
    return NodeRemoval(graph, insights=None, s3=None, bucket="b", ops_table=ops, clock=clock)  # type: ignore[arg-type]


ORG = Node(id="organization/1", type=NodeType.ORGANIZATION, title="Octank")
BIG = Node(id="organization/2", type=NodeType.ORGANIZATION, title="Hub", in_degree=MAX_DELETE_EDGES + 1)
ITEM = {"pk": "GRAPHDELETE", "sk": ORG.id, "requested_by": "user:u-admin"}


def test_queue_raises_a_queue_write_error_that_is_not_a_lost_condition(clock: FixedClock) -> None:
    with pytest.raises(ClientError, match="Throttling"):
        _removal(_Graph(ORG), _Ops(put=["ThrottlingException"]), clock).queue(ORG, "user:u-admin")


def test_queue_raises_a_take_over_error_that_is_not_a_lost_condition(clock: FixedClock) -> None:
    # Queued already (the claimed put loses its condition), flagged, then the take-over write is throttled.
    ops = _Ops(put=[LOST], update=["ThrottlingException"])
    with pytest.raises(ClientError, match="Throttling"):
        _removal(_Graph(ORG), ops, clock).queue(ORG, "user:u-admin")


def test_enqueue_raises_a_put_error_that_is_not_a_lost_condition(clock: FixedClock) -> None:
    with pytest.raises(ClientError, match="Throttling"):
        _removal(_Graph(ORG), _Ops(put=["ThrottlingException"]), clock).enqueue(ORG, "module:x")


def test_enqueue_raises_an_update_error_that_is_not_a_lost_condition(clock: FixedClock) -> None:
    with pytest.raises(ClientError, match="Throttling"):
        _removal(_Graph(ORG), _Ops(put=[LOST], update=["ThrottlingException"]), clock).enqueue(ORG, "module:x")


def test_enqueue_refuses_an_item_that_keeps_changing(clock: FixedClock) -> None:
    # Each round: there for the put, gone or unclaimed for the update, gone again for the read.
    ops = _Ops(put=[LOST] * 3, update=[LOST] * 3)
    with pytest.raises(ConflictError, match="kept changing"):
        _removal(_Graph(ORG), ops, clock).enqueue(ORG, "module:x")


@pytest.mark.parametrize(
    "refusal",
    [ConflictError("held by a merge", details={"into": "organization/9"}), NotFoundError("gone")],
)
def test_sweep_leaves_a_large_node_it_cannot_flag(
    clock: FixedClock, refusal: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    graph = _Graph(BIG, flag=refusal)
    item = {**ITEM, "sk": BIG.id}
    ops = _Ops()
    ops.items[BIG.id] = dict(item)  # a copy: a change made in place to the stored item shows
    with caplog.at_level(logging.WARNING, logger="insights_radar.graph.moderation"):
        assert _removal(graph, ops, clock)._sweep_one(item, None) == 0
    assert ops.items[BIG.id] == item  # still queued and unchanged, for the next sweep
    assert ops.updates == []
    if isinstance(refusal, ConflictError):
        assert "waits for a merge" in caplog.text


def test_sweep_leaves_a_small_node_whose_remove_is_refused(clock: FixedClock, caplog: pytest.LogCaptureFixture) -> None:
    graph = _Graph(ORG, flag=ConflictError("the graph is busy"))
    ops = _Ops()
    ops.items[ORG.id] = dict(ITEM)
    with caplog.at_level(logging.WARNING, logger="insights_radar.graph.moderation"):
        assert _removal(graph, ops, clock)._sweep_one(ITEM, None) == 0
    assert ops.items[ORG.id] == ITEM  # still queued and unchanged, for the next sweep
    assert ops.updates == []
    assert "left for the next sweep" in caplog.text


def test_take_drafts_stops_when_the_sweep_is_out_of_time(clock: FixedClock) -> None:
    idea = Node(id="content_idea/1", type=NodeType.CONTENT_IDEA, title="Idea")
    graph = _Graph(idea)
    graph.drafts = [Edge(idea.id, EdgeType.HAS_DRAFT, "content_draft/1")]
    removal = _removal(graph, _Ops(), clock)
    removal._take_drafts(idea.id, ITEM, None, stop=time.monotonic() - 1)
    assert graph.read == []  # no draft read, so none removed: the drafts wait for the next sweep


def test_take_drafts_logs_the_remove_error_when_the_check_read_fails(
    clock: FixedClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    idea = Node(id="content_idea/1", type=NodeType.CONTENT_IDEA, title="Idea")
    graph = _Graph(idea)
    graph.drafts = [Edge(idea.id, EdgeType.HAS_DRAFT, "content_draft/1")]
    removal = _removal(graph, _Ops(), clock)

    def failing_remove(draft: Node) -> None:
        graph.get_error[draft.id] = RuntimeError("read timed out")  # the check after the failure fails too
        raise RuntimeError("delete failed")

    monkeypatch.setattr(removal, "remove", failing_remove)
    with caplog.at_level(logging.WARNING, logger="insights_radar.graph.moderation"):
        removal._take_drafts(idea.id, ITEM, None)
    assert "could not remove draft content_draft/1" in caplog.text
    assert "delete failed" in caplog.text  # the remove's error is the one logged
    assert "1 drafts could not be removed" in caplog.text
