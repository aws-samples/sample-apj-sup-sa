# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The indexer's re-embed gate (the internal radar's F-24): a node whose search text is unchanged keeps its
stored vector, and anything that could change the vector embeds again."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

from insights_radar.graph.indexer import OutboxIndexer
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.graph.search import (
    DIMENSIONS,
    HashEmbedder,
    InMemoryVectorIndex,
    TitanEmbedder,
    embedding_input_digest,
)


class _Counting(HashEmbedder):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        return super().embed(text)


def _indexer(index: Any, embedder: _Counting) -> OutboxIndexer:
    # index_node reads nothing from the graph, so no repository is needed here.
    return OutboxIndexer(cast(Any, None), index, embedder)


NODE = Node(id="signal/1", type=NodeType.SIGNAL, title="Port congestion in Rotterdam", summary="Ships wait")


def test_an_unchanged_node_reuses_its_stored_vector() -> None:
    index, emb = InMemoryVectorIndex(), _Counting()
    ix = _indexer(index, emb)
    assert ix.index_node(NODE)
    first = index.vectors[NODE.id][0]
    assert ix.index_node(replace(NODE, private=True))  # a field outside the search text
    assert emb.calls == 1 and ix.embeddings_reused == 1
    assert index.vectors[NODE.id][0] == first
    assert index.vectors[NODE.id][1]["private"] is True  # the document itself is still rewritten


def test_a_changed_search_text_embeds_again() -> None:
    index, emb = InMemoryVectorIndex(), _Counting()
    ix = _indexer(index, emb)
    ix.index_node(NODE)
    ix.index_node(replace(NODE, title="Port congestion in Antwerp"))
    assert emb.calls == 2 and ix.embeddings_reused == 0
    assert index.vectors[NODE.id][1]["embedding_input"] == embedding_input_digest(
        replace(NODE, title="Port congestion in Antwerp").search_text, emb.fingerprint
    )


def test_a_vector_from_another_model_is_not_reused() -> None:
    index, emb = InMemoryVectorIndex(), _Counting()
    old = embedding_input_digest(NODE.search_text, "amazon.titan-embed-text-v1|dims=1024|normalize=true|v1")
    index.put(NODE.id, [0.0] * 4, {"embedding_input": old})
    ix = _indexer(index, emb)
    ix.index_node(NODE)
    assert emb.calls == 1
    assert old != embedding_input_digest(NODE.search_text, emb.fingerprint)


def test_the_fingerprint_names_the_model_and_its_settings() -> None:
    """Code review 4287d97f #6: the digest named the default model whatever the embedder was."""
    runtime: Any = None
    default, small, other = (
        TitanEmbedder(runtime),
        TitanEmbedder(runtime, dimensions=256),
        TitanEmbedder(runtime, model_id="amazon.titan-embed-text-v1"),
    )
    assert len({default.fingerprint, small.fingerprint, other.fingerprint, HashEmbedder().fingerprint}) == 4
    assert HashEmbedder(64).fingerprint != HashEmbedder(32).fingerprint


class _Unnamed:
    """An embedder that does not say what its vectors are."""

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        return [1.0, 0.0]


def test_an_embedder_without_a_fingerprint_always_embeds_and_records_no_digest() -> None:
    index, emb = InMemoryVectorIndex(), _Unnamed()
    ix = OutboxIndexer(cast(Any, None), index, emb)
    ix.index_node(NODE)
    ix.index_node(NODE)
    assert emb.calls == 2 and ix.embeddings_reused == 0
    assert "embedding_input" not in index.vectors[NODE.id][1]


def test_a_document_written_before_the_gate_embeds_again() -> None:
    index, emb = InMemoryVectorIndex(), _Counting()
    index.put(NODE.id, [0.0] * 4, {"title": NODE.title})  # no embedding_input: an older release's document
    _indexer(index, emb).index_node(NODE)
    assert emb.calls == 1


class _NoLookup:
    """An index with no stored_vector, as a test double may be."""

    def __init__(self) -> None:
        self.puts: list[str] = []

    def put(self, key: str, vector: Any, metadata: dict[str, Any]) -> None:
        self.puts.append(key)


def test_an_index_without_the_lookup_always_embeds() -> None:
    index, emb = _NoLookup(), _Counting()
    ix = _indexer(index, emb)
    ix.index_node(NODE)
    ix.index_node(NODE)
    assert emb.calls == 2 and index.puts == [NODE.id, NODE.id]


def test_a_draft_is_removed_and_never_embedded() -> None:
    index, emb = InMemoryVectorIndex(), _Counting()
    index.put("draft/1", [0.0] * 4, {})
    assert not _indexer(index, emb).index_node(Node(id="draft/1", type=NodeType.CONTENT_DRAFT, title="d"))
    assert emb.calls == 0 and "draft/1" not in index.vectors


# ---- the OpenSearch lookup --------------------------------------------------------


def _os(answers: list[tuple[int, Any]]) -> tuple[Any, Any]:
    from insights_radar.graph.opensearch import OpenSearchIndex
    from tests.unit.test_graph_search import _FakeHttp, _FakeSession

    http = _FakeHttp(answers)
    return OpenSearchIndex(
        "abc.aoss.amazonaws.com", "nodes", session=_FakeSession(), http=http, sleep=lambda _s: None
    ), http


def test_the_lookup_asks_for_that_node_and_digest_and_returns_the_vector() -> None:
    import json

    vector = [0.5, 1, -0.25] + [0.0] * (DIMENSIONS - 3)
    idx, http = _os([(200, {"hits": {"hits": [{"_id": "d1", "_source": {"embedding": vector}}]}})])
    assert idx.stored_vector("signal/1", "abc") == [float(x) for x in vector]
    sent = json.loads(http.sent[0].body)
    assert sent["size"] == 1 and sent["_source"] == ["embedding"]
    assert sent["query"]["bool"]["filter"] == [{"term": {"node_id": "signal/1"}}, {"term": {"embedding_input": "abc"}}]


def test_no_match_or_a_malformed_vector_is_none() -> None:
    idx, _ = _os([(200, {"hits": {"hits": []}})])
    assert idx.stored_vector("signal/1", "abc") is None
    # Code review 4287d97f #7: a short vector, and booleans (ints to isinstance), are refused too.
    for bad in ([], ["x"], "v", None, [True, "1"], [0.5] * (DIMENSIONS - 1), [True] * DIMENSIONS):
        idx, _ = _os([(200, {"hits": {"hits": [{"_id": "d1", "_source": {"embedding": bad}}]}})])
        assert idx.stored_vector("signal/1", "abc") is None, bad


def test_a_refused_lookup_is_none_so_the_node_embeds() -> None:
    idx, _ = _os([(400, {"error": "no such field"})])
    assert idx.stored_vector("signal/1", "abc") is None


def test_an_unreachable_collection_raises_rather_than_embedding_for_nothing() -> None:
    import pytest

    from insights_radar.graph.opensearch import SearchIndexUnavailable

    idx, _ = _os([(503, {})] * 4)
    with pytest.raises(SearchIndexUnavailable):
        idx.stored_vector("signal/1", "abc")
