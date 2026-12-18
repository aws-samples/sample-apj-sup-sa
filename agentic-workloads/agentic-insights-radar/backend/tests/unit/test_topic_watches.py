# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Topic watches (the internal radar's topic subscriptions): checked input, a reader's own list, and layer 1, the
records near a topic that the reader may see, in the digest window."""

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.core.clock import FixedClock, iso
from insights_radar.core.errors import NotFoundError, ValidationError
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.graph.search import HashEmbedder, InMemoryVectorIndex
from insights_radar.insights import topics as topics_mod
from insights_radar.insights.topics import (
    DEFAULT_THRESHOLD,
    MAX_TOPICS,
    TOPIC_MAX,
    TOPIC_TYPES,
    TopicMatcher,
    TopicStore,
    parse_simulate,
    parse_topic,
)
from tests.conftest import T0, make_table

# ---- input ---------------------------------------------------------------------------------------


def test_a_topic_is_trimmed_and_takes_the_defaults() -> None:
    assert parse_topic({"topic": "  EU   battery\nregulation "}) == (
        "EU battery regulation",
        DEFAULT_THRESHOLD,
        TOPIC_TYPES,
        "",
    )


def test_the_internal_radars_field_names_are_taken_too() -> None:
    _topic, threshold, types, _ = parse_topic(
        {"topic": "x", "similarity_threshold": 0.5, "knowledge_types": ["trend", "signal"]}
    )
    assert threshold == 0.5 and types == (NodeType.SIGNAL, NodeType.TREND)


@pytest.mark.parametrize(
    "body, message",
    [
        ({}, "topic is required"),
        ({"topic": "   "}, "topic is required"),
        ({"topic": 5}, "topic is required"),
        ({"topic": "x" * (TOPIC_MAX + 1)}, "too long"),
        ({"topic": "x", "threshold": 1.5}, "threshold"),
        ({"topic": "x", "threshold": -0.1}, "threshold"),
        ({"topic": "x", "threshold": True}, "threshold"),
        ({"topic": "x", "threshold": "0.3"}, "threshold"),
        ({"topic": "x", "types": []}, "types"),
        ({"topic": "x", "types": "signal"}, "types"),
        ({"topic": "x", "types": ["signal", "content_draft"]}, "unknown value"),
        ({"topic": "x", "types": [1]}, "unknown value"),
        ({"topic": "x", "label": "l" * 201}, "label"),
        ({"topic": "x", "label": 3}, "label"),
        ({"topic": "x", "treshold": 0.4}, "unknown field"),
    ],
)
def test_bad_input_is_refused_with_a_reason(body: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        parse_topic(body)


def test_a_topic_at_the_limit_and_the_threshold_bounds_are_accepted() -> None:
    assert parse_topic({"topic": "x" * TOPIC_MAX, "threshold": 0})[1] == 0.0
    assert parse_topic({"topic": "x", "threshold": 1})[1] == 1.0


def test_simulate_takes_a_since_and_refuses_a_bad_or_future_one() -> None:
    now, week = "2026-10-02T08:00:00.000Z", "2026-09-25T08:00:00.000Z"
    assert parse_simulate({"topic": "x"}, now, week)[3] == week
    assert parse_simulate({"topic": "x", "since": ""}, now, week)[3] == week
    assert parse_simulate({"topic": "x", "since": "2026-10-01T00:00:00Z"}, now, week)[3].startswith("2026-10-01")
    with pytest.raises(ValidationError, match="ISO 8601"):
        parse_simulate({"topic": "x", "since": "yesterday"}, now, week)
    with pytest.raises(ValidationError, match="future"):
        parse_simulate({"topic": "x", "since": "2027-01-01T00:00:00Z"}, now, week)
    with pytest.raises(ValidationError, match="unknown field"):
        parse_simulate({"topic": "x", "label": "y"}, now, week)


# ---- the store -----------------------------------------------------------------------------------


@pytest.fixture
def store(aws: None) -> TopicStore:
    return TopicStore(make_table("mr-topics-test"), FixedClock(T0))


def test_a_reader_creates_lists_updates_and_removes_topics(store: TopicStore) -> None:
    w = store.create("u1", {"topic": "port congestion", "threshold": 0.4, "types": ["signal"], "label": "Ports"})
    assert w.to_json() == {
        "id": w.id,
        "topic": "port congestion",
        "threshold": 0.4,
        "types": ["signal"],
        "label": "Ports",
        "at": iso(T0),
    }
    assert [x.id for x in store.list("u1")] == [w.id] and store.list("u2") == []
    changed = store.update("u1", w.id, {"threshold": 0.6})
    assert changed.threshold == 0.6 and changed.topic == "port congestion" and changed.types == (NodeType.SIGNAL,)
    store.delete("u1", w.id)
    assert store.list("u1") == []
    with pytest.raises(NotFoundError):
        store.delete("u1", w.id)


def test_another_readers_topic_cannot_be_read_changed_or_removed(store: TopicStore) -> None:
    w = store.create("u1", {"topic": "port congestion"})
    for call in (lambda: store.get("u2", w.id), lambda: store.update("u2", w.id, {}), lambda: store.delete("u2", w.id)):
        with pytest.raises(NotFoundError):
            call()
    assert store.get("u1", w.id).topic == "port congestion"


def test_the_same_topic_twice_and_more_than_the_limit_are_refused(store: TopicStore) -> None:
    store.create("u1", {"topic": "Port congestion"})
    with pytest.raises(ValidationError, match="already watch"):
        store.create("u1", {"topic": "port   CONGESTION"})
    other = store.create("u1", {"topic": "rail strikes"})
    with pytest.raises(ValidationError, match="already watch"):
        store.update("u1", other.id, {"topic": "port congestion"})
    for i in range(MAX_TOPICS - 2):
        store.create("u1", {"topic": f"topic {i}"})
    with pytest.raises(ValidationError, match=f"at most {MAX_TOPICS}"):
        store.create("u1", {"topic": "one too many"})


def test_an_update_is_checked_like_a_create(store: TopicStore) -> None:
    w = store.create("u1", {"topic": "x"})
    with pytest.raises(ValidationError, match="threshold"):
        store.update("u1", w.id, {"threshold": 2})
    with pytest.raises(ValidationError, match="unknown field"):
        store.update("u1", w.id, {"id": "other"})


# ---- layer 1 -------------------------------------------------------------------------------------


class _Graph:
    def __init__(self, nodes: list[Node]) -> None:
        self.nodes = {n.id: n for n in nodes}

    def get_many(self, ids: list[str], **_: Any) -> dict[str, Node]:
        return {i: self.nodes[i] for i in ids if i in self.nodes}


class _Counting(HashEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        return super().embed(text)


def _node(nid: str, title: str, at: str, t: NodeType = NodeType.SIGNAL, **kw: Any) -> Node:
    return Node(id=nid, type=t, title=title, summary=title, updated_at=at, **kw)


AFTER, UNTIL = "2026-10-01T00:00:00.000Z", "2026-10-02T00:00:00.000Z"
IN = "2026-10-01T12:00:00.000Z"


def _matcher(nodes: list[Node]) -> tuple[TopicMatcher, _Counting]:
    index, emb = InMemoryVectorIndex(), _Counting()
    for n in nodes:
        index.put(n.id, emb.embed(n.search_text), {"type": n.type.value, "updated_at": n.updated_at})
    emb.calls = 0
    return TopicMatcher(_Graph(nodes), index, emb), emb  # type: ignore[arg-type]


def test_near_records_in_the_window_are_found_newest_first() -> None:
    near = _node("signal/1", "port congestion rotterdam", IN)
    newer = _node("signal/2", "port congestion antwerp", "2026-10-01T18:00:00.000Z")
    far = _node("signal/3", "quarterly bakery prices", IN)
    old = _node("signal/4", "port congestion hamburg", "2026-09-01T00:00:00.000Z")
    m, _ = _matcher([near, newer, far, old])
    got = m.matches("port congestion", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False)
    assert [x.node.id for x in got] == ["signal/2", "signal/1"]
    assert all(0.3 <= x.similarity <= 1.0 for x in got)


def test_the_threshold_decides_and_one_is_only_an_exact_match() -> None:
    near = _node("signal/1", "port congestion rotterdam", IN)
    m, _ = _matcher([near])
    assert m.matches("port congestion", 0.0, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False)
    assert not m.matches("port congestion", 0.99, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False)


def test_hidden_records_types_left_out_and_unseen_types_are_not_shown() -> None:
    sig = _node("signal/1", "port congestion", IN)
    gap = _node("gap/1", "port congestion", IN, NodeType.GAP)
    secret = _node("signal/2", "port congestion", IN, private=True)
    m, _ = _matcher([sig, gap, secret])

    def hidden(n: Node) -> bool:
        return n.private

    def ids(types: Any, unseen: frozenset[NodeType] = frozenset()) -> list[str]:
        got = m.matches("port congestion", 0.3, types, after=AFTER, until=UNTIL, hidden=hidden, unseen=unseen)
        return sorted(x.node.id for x in got)

    assert ids(TOPIC_TYPES) == ["gap/1", "signal/1"]
    assert ids((NodeType.SIGNAL,)) == ["signal/1"]
    assert ids(TOPIC_TYPES, frozenset({NodeType.GAP})) == ["signal/1"]
    assert ids((NodeType.GAP,), frozenset({NodeType.GAP})) == []  # nothing left to look for: no query at all


def test_a_record_removed_from_the_graph_since_it_was_indexed_is_not_shown() -> None:
    gone = _node("signal/1", "port congestion", IN)
    m, _ = _matcher([gone])
    m._graph.nodes.clear()  # type: ignore[attr-defined]
    assert m.matches("port congestion", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False) == []


def test_a_topic_is_embedded_once_per_run_however_many_readers_watch_it() -> None:
    m, emb = _matcher([_node("signal/1", "port congestion", IN)])
    for _ in range(3):
        m.matches("port congestion", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False)
    m.matches("rail strikes", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False)
    assert emb.calls == 2


class _ScoredIndex(InMemoryVectorIndex):
    """An index whose scores are OpenSearch's cosinesimil scores: (2 - d) / 2 of the in-memory distance d."""

    def query(self, vector: Any, top_k: int, filters: Any) -> Any:
        from insights_radar.graph.search import VectorHit

        return [VectorHit(h.key, (2 - h.distance) / 2, h.metadata) for h in super().query(vector, top_k, filters)]

    @staticmethod
    def cosine(score: float) -> float:
        return 2 * score - 1


def test_an_index_that_scores_otherwise_is_turned_back_into_cosine() -> None:
    n = _node("signal/1", "quarterly bakery prices", IN)
    index, emb = _ScoredIndex(), HashEmbedder()
    index.put(n.id, emb.embed(n.search_text), {"type": "signal", "updated_at": n.updated_at})
    m = TopicMatcher(_Graph([n]), index, emb)  # type: ignore[arg-type]
    # The raw score of an unrelated record is about 0.5; as a cosine it is about 0, under the threshold.
    assert m.matches("port congestion", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False) == []


def test_each_index_turns_its_own_score_into_a_cosine() -> None:
    from insights_radar.graph.opensearch import OpenSearchIndex

    assert InMemoryVectorIndex.cosine(0.0) == 1.0 and InMemoryVectorIndex.cosine(1.0) == 0.0
    assert OpenSearchIndex.cosine(1.0) == 1.0 and OpenSearchIndex.cosine(0.5) == 0.0
    assert OpenSearchIndex.cosine(0.65) == pytest.approx(0.30)


def test_an_index_that_cannot_say_how_it_scores_matches_nothing() -> None:
    class _Plain:
        def query(self, *a: Any) -> Any:
            raise AssertionError("not asked")

    m = TopicMatcher(_Graph([]), _Plain(), HashEmbedder())  # type: ignore[arg-type]
    assert m.matches("x", 0.3, TOPIC_TYPES, after=AFTER, until=UNTIL, hidden=lambda n: False) == []


@pytest.mark.parametrize("body", [{"threshold": None}, {"label": None, "types": None}])
def test_a_null_in_a_change_is_refused_and_leaves_the_topic(store: TopicStore, body: dict[str, Any]) -> None:
    w = store.create("u1", {"topic": "port congestion", "threshold": 0.6, "label": "Ports"})
    with pytest.raises(ValidationError, match="null is not a value"):
        store.update("u1", w.id, body)
    assert store.get("u1", w.id) == w


def test_the_topic_vector_cache_keeps_the_most_recent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(topics_mod, "VECTOR_CACHE", 2)
    m, emb = _matcher([])
    m._vector("a")
    m._vector("b")
    m._vector("a")  # a is now the most recent
    m._vector("c")  # b goes
    assert emb.calls == 3 and len(m._vectors) == 2
    m._vector("a")
    assert emb.calls == 3  # still cached
    m._vector("b")
    assert emb.calls == 4  # evicted, so embedded again
