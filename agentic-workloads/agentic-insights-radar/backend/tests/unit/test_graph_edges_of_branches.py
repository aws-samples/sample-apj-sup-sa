# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The graph, search and indexer branches no larger scenario reaches: each is a real outcome a caller
can see (a page that stops early, a gone node, an id that collided, an empty write)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.core.dynamo import _to_ddb
from insights_radar.core.errors import ConflictError
from insights_radar.graph import repository as repository_module
from insights_radar.graph.cypher import DuplicateId
from insights_radar.graph.indexer import OutboxIndexer, Reindexer
from insights_radar.graph.model import Node
from insights_radar.graph.opensearch import OpenSearchIndex, SearchIndexError
from insights_radar.graph.registry import EdgeType, NodeType
from insights_radar.graph.repository import GraphRepository
from insights_radar.graph.search import HashEmbedder, HybridSearch, InMemoryVectorIndex, tokenize
from tests.graph_faults import Faulty
from tests.unit.test_graph_search import _FakeHttp, _FakeSession

URL = "https://news.example.com/a"


def test_a_float_goes_to_dynamodb_as_a_decimal() -> None:
    assert _to_ddb({"c": [0.25]}) == {"c": [Decimal("0.25")]}


def test_the_search_adapter_needs_no_request_for_no_ids_and_takes_a_bare_filter_value() -> None:
    idx = OpenSearchIndex("abc.aoss.amazonaws.com", "nodes", session=_FakeSession(), http=_FakeHttp([]))
    assert idx._doc_ids([]) == []  # nothing to look up: no request is made
    assert OpenSearchIndex._filters({"type": "fact"}) == [{"term": {"type": "fact"}}]


def test_a_word_stem_in_the_title_scores_below_the_whole_word() -> None:
    tariffs = Node(id="fact/1", type=NodeType.FACT, title="New tariffs on steel")
    assert HybridSearch.keyword_score(tokenize("tariff"), tariffs) == 1.5  # half a whole-word title hit
    assert HybridSearch.keyword_score(tokenize("tariffs"), tariffs) > 3.0
    assert HybridSearch.keyword_score(tokenize("tar"), tariffs) == 0.0  # too short to stem


class _NoKeyword(InMemoryVectorIndex):
    def keyword(self, text: str, top_k: int, filters: dict[str, Any] | None) -> list[Any]:
        raise SearchIndexError("collection unavailable")


def test_the_keyword_fallback_pool_leaves_out_what_the_query_does_not_mention(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    hit = repo.create(Node(id="", type=NodeType.SIGNAL, title="Port congestion in Rotterdam"), "u")
    repo.create(Node(id="", type=NodeType.SIGNAL, title="Steel prices fall"), "u")  # in the pool, never shown
    result = HybridSearch(repo, _NoKeyword(), HashEmbedder()).search_result("congestion", types=[NodeType.SIGNAL])
    assert result.degraded and [h.node.id for h in result.hits] == [hit.id]


def test_the_indexer_stops_after_its_rounds_with_the_rest_still_pending(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    for i in range(3):
        repo.create(Node(id="", type=NodeType.SIGNAL, title=f"signal {i}"), "u")
    rep = OutboxIndexer(repo, InMemoryVectorIndex(), HashEmbedder()).drain(rounds=1, batch=2)
    assert rep.indexed == 2 and len(repo.pending_changes()) == 1  # the next minute's run takes it


class _Boom:
    def embed(self, text: str) -> list[float]:
        raise RuntimeError("throttled")


def test_a_failure_with_no_one_to_tell_is_still_reported(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    n = repo.create(Node(id="", type=NodeType.SIGNAL, title="s"), "u")
    assert OutboxIndexer(repo, InMemoryVectorIndex(), _Boom()).drain().failed_ids == [n.id]


def test_a_full_reindex_skips_a_node_deleted_between_listing_and_reading(
    cypher: Any, clock: FixedClock, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = GraphRepository(cypher, clock)
    kept = repo.create(Node(id="", type=NodeType.SIGNAL, title="kept"), "u")
    monkeypatch.setattr(repo, "node_ids", lambda after="", limit=500: ["signal/gone", kept.id])
    index = InMemoryVectorIndex()
    out = Reindexer(ops_table, repo, OutboxIndexer(repo, index, HashEmbedder())).all()
    assert out["indexed"] == 1 and out["failed"] == [] and list(index.vectors) == [kept.id]


def test_a_create_whose_window_lapsed_asks_for_a_retry_when_it_may_not_retry(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    first, created = repo.create_once(Node(id="", type=NodeType.FACT, title="f", evidence_url=URL), "u", "run-1#f")
    assert created
    clock.advance(timedelta(days=repository_module.DEDUPE_DAYS + 1))
    with pytest.raises(ConflictError, match="concurrently"):
        repo.create_once(Node(id="", type=NodeType.FACT, title="f", evidence_url=URL), "u", "run-1#f", retry=False)
    again, created = repo.create_once(Node(id="", type=NodeType.FACT, title="f", evidence_url=URL), "u", "run-1#f")
    assert created and again.id != first.id  # a retry takes the lapsed key


def test_only_outputs_have_a_newest_list(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme"), "u")
    page = repo.newest(NodeType.ORGANIZATION)
    assert page.items == [] and page.cursor is None


def test_a_link_that_collides_with_one_being_removed_asks_for_a_retry(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    a = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="A Co"), "u")[0]
    b = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="B Co"), "u")[0]
    repo._cypher = Faulty(cypher, "CREATE (a)-[r", error=DuplicateId("taken"))
    with pytest.raises(ConflictError, match="being changed concurrently"):
        repo.link(a.id, EdgeType.PARTNERS_WITH, b.id, "u")  # the id is taken, yet no edge is there


def test_edges_per_node_are_capped_in_a_batch_read(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Hub"), "u")[0]
    for name in ("One", "Two"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=name), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 1)
    assert len(repo._edges_many([hub.id])[hub.id]) == 1


def test_a_busy_node_is_capped_in_the_graph_and_a_quiet_one_read_in_full(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 64c647c #5: the cap is a LIMIT in the query, so a node with thousands of links never sends them.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Busy Hub"), "u")[0]
    quiet = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Quiet Co"), "u")[0]
    for name in ("Uno", "Dos", "Tres"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=name), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    repo.link(quiet.id, EdgeType.PARTNERS_WITH, other.id, "u")
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 2)
    before = len(cypher.queries)
    got = repo._edges_many([hub.id, quiet.id])
    assert len(got[hub.id]) == 2 and len(got[quiet.id]) == 1
    limited = [q for q in cypher.queries[before:] if "LIMIT $lim" in str(q)]
    assert len(limited) == 2  # only the busy node is read on its own, one query per direction (7e7011f #3)
    assert repo._edges_many([]) == {}
    capped: set[str] = set()
    repo._edges_many([hub.id, quiet.id], capped)
    assert capped == {hub.id}


def test_a_neighbourhood_through_a_busy_node_says_it_is_truncated(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review e0762b1 #4: a busy node's edges were cut to the hop cap, yet truncated stayed False.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Busy Hub"), "u")[0]
    for name in ("Uno", "Dos", "Tres"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=name), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    assert repo.neighborhood(hub.id, depth=2).truncated is False
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 2)
    hood = repo.neighborhood(hub.id, depth=2)
    assert hood.truncated is True and len(hood.edges) == 2


def test_a_filtered_neighbourhood_through_a_busy_node_keeps_the_wanted_links(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 4447855 #1: the hop cap was taken across every edge type before the filter, so a busy
    # node's other links crowded out the wanted ones, and truncated was set by links the caller did not ask for.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Filtered Hub"), "u")[0]
    for name in ("Aa", "Bb", "Cc"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"Partner {name}"), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    rival = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Rival Co"), "u")[0]
    repo.link(hub.id, EdgeType.COMPETES_WITH, rival.id, "u")
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 2)
    hood = repo.neighborhood(hub.id, depth=2, edge_types=[EdgeType.COMPETES_WITH])
    assert [e.type for e in hood.edges] == [EdgeType.COMPETES_WITH] and hood.truncated is False
    assert {n.id for n in hood.nodes} == {hub.id, rival.id}
    wide = repo.neighborhood(hub.id, depth=2)
    assert wide.truncated is True and len(wide.edges) == 2
    typed = repo._edges_many([hub.id], node_types={NodeType.ORGANIZATION})
    assert len(typed[hub.id]) == 2  # a node type filter runs in the graph too


def test_the_neighbour_pager_filters_without_degree_counts_and_counts_the_page(cypher: Any, clock: FixedClock) -> None:
    # Code review 4447855 #2: every neighbour was loaded with its two edge counts just to apply the rule.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Counted Hub"), "u")[0]
    for name in ("One", "Two", "Three"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"Neighbour {name}"), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    seen: list[int] = []
    before = len(cypher.queries)
    page = repo.neighborhood(hub.id, offset=0, max_nodes=3, blocked=lambda n: seen.append(n.degree) or False)
    assert seen == [0, 0, 0, 1, 1]  # the rule saw the light read, then again the page read with counts
    assert page.total == 3 and page.truncated is True and len(page.nodes) == 3
    assert all(n.degree == 1 for n in page.nodes if n.id != hub.id)  # the page is read with its counts
    counted = [q for q in cypher.queries[before:] if "count(_ri)" in str(q)]
    assert len(counted) == 2  # the root and the page, not every neighbour
    assert repo.get_many([hub.id], degrees=False)[hub.id].degree == 0


def test_a_node_made_private_between_the_reads_is_not_returned(cypher: Any, clock: FixedClock) -> None:
    # Code review 7e7011f #1: the second read of the page, and the walk's final read, skipped the rule.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Racing Hub"), "u")[0]
    for name in ("Alpha", "Beta"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"Racer {name}"), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    calls: list[str] = []

    def flips(n: Node) -> bool:  # passes a node the first time it is seen, blocks it after
        calls.append(n.id)
        return n.title == "Racer Beta" and calls.count(n.id) > 1

    page = repo.neighborhood(hub.id, offset=0, max_nodes=5, blocked=flips)
    assert {n.title for n in page.nodes} == {"Racing Hub", "Racer Alpha"} and len(page.edges) == 1
    assert page.total == 1 and not page.truncated  # code review b95589b #4
    calls.clear()
    walk = repo.neighborhood(hub.id, depth=2, blocked=flips)
    assert {n.title for n in walk.nodes} == {"Racing Hub", "Racer Alpha"} and len(walk.edges) == 1


def test_a_busy_node_keeps_its_incoming_links(cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> None:
    # Code review 7e7011f #3: the capped read crossed both directions, so outgoing links crowded out incoming.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Two Way Hub"), "u")[0]
    outs = [repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"Out {i}"), "u")[0] for i in range(4)]
    for o in outs:
        repo.link(hub.id, EdgeType.PARTNERS_WITH, o.id, "u")
    src = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="In Source"), "u")[0]
    repo.link(src.id, EdgeType.COMPETES_WITH, hub.id, "u")
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 4)
    got = repo._edges_many([hub.id])[hub.id]
    assert len(got) == 4 and sum(e.target == hub.id for e in got) == 1


def test_a_merge_reports_only_the_aliases_that_fit(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 4447855 #4: aliases past the cap were reported as added, yet never stored.
    repo = GraphRepository(cypher, clock)
    keep = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Keep Motors", aliases=("KM",)), "u")[0]
    dup = repo.upsert_entity(
        Node(id="", type=NodeType.ORGANIZATION, title="Keep Motor Co", aliases=("KMC", "Keep Mtrs")), "u"
    )[0]
    monkeypatch.setattr(repository_module, "ALIASES_MAX", 3)
    dry = repo.merge_entity(dup.id, keep.id, "admin@example.com")
    assert dry["aliases_added"] == ["Keep Motor Co", "KMC"] and dry["aliases_dropped"] == ["Keep Mtrs"]
    repo.merge_entity(dup.id, keep.id, "admin@example.com", apply=True)
    assert repo.get(keep.id).aliases == ("KM", "Keep Motor Co", "KMC")


def test_the_neighbour_pager_counts_every_neighbour_past_the_hop_cap(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 64c647c #7: the pager read only MAX_EDGES_PER_HOP edges, so its total and later pages were short.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Paged Hub"), "u")[0]
    for name in ("Alpha Co", "Beta Co", "Gamma Co"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=name), "u")[0]
        repo.link(other.id, EdgeType.PARTNERS_WITH, hub.id, "u")
    monkeypatch.setattr(repository_module, "MAX_EDGES_PER_HOP", 1)
    page = repo.neighborhood(hub.id, offset=2, max_nodes=2)
    assert page.total == 3 and len(page.nodes) == 2  # the root and the third neighbour


def test_acknowledging_nothing_runs_no_query(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    before = len(cypher.queries)
    repo.ack_changes([])
    assert len(cypher.queries) == before


def test_a_capped_read_of_both_directions_keeps_incoming_links(cypher: Any, clock: FixedClock) -> None:
    # Code review 3286fc3 #6: outgoing edges came first and filled the whole cap.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Two Way Hub"), "u")[0]
    for name in ("Out One", "Out Two", "Out Three"):
        other = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=name), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, other.id, "u")
    source = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="In One"), "u")[0]
    repo.link(source.id, EdgeType.PARTNERS_WITH, hub.id, "u")
    got = repo.edges(hub.id, limit=2)
    assert len(got) == 2 and {e.source for e in got} == {hub.id, source.id}
    assert len(repo.edges(hub.id, limit=3)) == 3 and len(repo.edges(hub.id, limit=None)) == 4
    assert [e.source for e in repo.edges(hub.id, direction="in", limit=5)] == [source.id]
    assert len(repo.edges(hub.id, limit=10)) == 4  # under the cap: everything


def test_a_node_found_only_through_one_made_private_is_not_returned(cypher: Any, clock: FixedClock) -> None:
    # Code review b95589b #1: the final re-check dropped the bridge but kept what lay behind it, as a lone node.
    repo = GraphRepository(cypher, clock)
    root = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Bridge Root"), "u")[0]
    mid = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Bridge Middle"), "u")[0]
    far = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Bridge Far"), "u")[0]
    repo.link(root.id, EdgeType.PARTNERS_WITH, mid.id, "u")
    repo.link(mid.id, EdgeType.PARTNERS_WITH, far.id, "u")
    calls: list[str] = []

    def flips(n: Node) -> bool:  # the middle passes the walk, then is made private before the final read
        calls.append(n.id)
        return n.id == mid.id and calls.count(n.id) > 1

    walk = repo.neighborhood(root.id, depth=2, blocked=flips)
    assert [n.id for n in walk.nodes] == [root.id] and walk.edges == []


def test_a_page_with_a_node_made_private_is_filled_from_the_next(cypher: Any, clock: FixedClock) -> None:
    # Code review e323cd1 #1: the short page made the client's next offset skip a visible neighbour.
    repo = GraphRepository(cypher, clock)
    hub = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Pager Hub"), "u")[0]
    others = {}
    for name in ("A", "B", "C", "D"):
        o = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=f"Pager {name}"), "u")[0]
        repo.link(hub.id, EdgeType.PARTNERS_WITH, o.id, "u")
        others[o.id] = name
    first = sorted(others)
    b = first[1]
    calls: list[str] = []

    def flips(n: Node) -> bool:  # the second neighbour passes the light read, then is made private
        calls.append(n.id)
        return n.id == b and calls.count(n.id) > 1

    page = repo.neighborhood(hub.id, offset=0, max_nodes=3, blocked=flips)
    assert [n.id for n in page.nodes[1:]] == [first[0], first[2]] and page.total == 3 and page.truncated
    nxt = repo.neighborhood(hub.id, offset=2, max_nodes=3, blocked=lambda n: n.id == b)
    assert [n.id for n in nxt.nodes[1:]] == [first[3]] and not nxt.truncated


def test_a_walk_drops_what_only_a_deleted_bridge_reached(
    cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review e323cd1 #3: without a visibility rule, a bridge deleted mid-walk left the far node as a lone node.
    repo = GraphRepository(cypher, clock)
    root = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Gone Root"), "u")[0]
    mid = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Gone Middle"), "u")[0]
    far = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Gone Far"), "u")[0]
    repo.link(root.id, EdgeType.PARTNERS_WITH, mid.id, "u")
    repo.link(mid.id, EdgeType.PARTNERS_WITH, far.id, "u")
    real = repo.get_many

    def without_mid(ids: Any, **kw: Any) -> dict[str, Node]:  # the final read finds the bridge deleted
        got = real(ids, **kw)
        if far.id in got:
            got.pop(mid.id, None)
        return got

    monkeypatch.setattr(repo, "get_many", without_mid)
    walk = repo.neighborhood(root.id, depth=2)
    assert [n.id for n in walk.nodes] == [root.id] and walk.edges == []
