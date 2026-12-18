# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""An upgrade from 1.0: the seed reads the retained DynamoDB graph table into Neptune, once."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest

from insights_radar.api import workers
from insights_radar.core.clock import FixedClock
from insights_radar.core.dynamo import MigrationLedger
from insights_radar.core.names import NameNormalizer
from insights_radar.graph import legacy
from insights_radar.graph.legacy import LegacyGraphImport
from insights_radar.graph.model import Node
from insights_radar.graph.registry import EdgeType, NodeType
from tests.conftest import make_table
from tests.integration.harness import TestContext

ACME, BOLT, FACT, GONE = (
    "organization/0190a000-0000-7000-8000-000000000001",
    "organization/0190a000-0000-7000-8000-000000000002",
    "fact/0190a000-0000-7000-8000-000000000003",
    "organization/0190a000-0000-7000-8000-000000000004",
)


def _node(node_id: str, title: str, **extra: Any) -> dict[str, Any]:
    """A node item as release 1.0 wrote it (numbers are Decimals, as boto3 returns them)."""
    node_type = node_id.split("/", maxsplit=1)[0]
    return {
        "pk": f"N#{node_id}",
        "sk": "META",
        "gsi1pk": f"T#{node_type}",
        "gsi1sk": f"2026-09-01T00:00:00.000Z#{node_id}",
        "kind": "node",
        "id": node_id,
        "type": node_type,
        "title": title,
        "summary": f"{title} summary",
        "description": "",
        "created_by": "u-editor",
        "created_at": "2026-09-01T00:00:00.000Z",
        "updated_at": "2026-09-02T00:00:00.000Z",
        "version": Decimal(3),
        "in_degree": Decimal(9),  # counters 1.0 kept; Neptune counts edges instead
        "out_degree": Decimal(9),
        **extra,
    }


def _edge(source: str, edge: EdgeType, target: str, **extra: Any) -> dict[str, Any]:
    return {
        "pk": f"N#{source}",
        "sk": f"E#{edge.value}#{target}",
        "gsi1pk": f"R#{target}",
        "gsi1sk": f"{edge.value}#{source}",
        "kind": "edge",
        "source": source,
        "target": target,
        "edge_type": edge.value,
        "created_by": "u-editor",
        "created_at": "2026-09-03T00:00:00.000Z",
        **extra,
    }


def _key(node_type: str, name: str, node_id: str) -> dict[str, Any]:
    return {"pk": f"K#{node_type}#{NameNormalizer.key(name)}", "sk": "KEY", "node_id": node_id, "kind": "key"}


@pytest.fixture
def table(aws: None) -> Any:
    t = make_table("air-1-0-graph")
    for item in [
        _node(
            ACME, "Acme Motors", fetched=True, attributes={"hq": "Detroit", "rank": Decimal("1.5")}, aliases=["Acme"]
        ),
        _node(BOLT, "Bolt Energy", private=True),
        _node(FACT, "Acme partners with Bolt", evidence_url="https://news.example.com/a", confidence=Decimal("0.8")),
        _key("organization", "Acme Motors", ACME),
        _key("organization", "Acme", ACME),
        _key("organization", "Bolt Energy", BOLT),
        _edge(ACME, EdgeType.PARTNERS_WITH, BOLT, confidence=Decimal("0.9"), run_id="run-1"),
        _edge(FACT, EdgeType.ABOUT, ACME),
        _edge(FACT, EdgeType.ABOUT, GONE),  # its target was deleted in 1.0: skipped
        {**_edge(ACME, EdgeType.USES, BOLT), "edge_type": "teleports_to"},  # a type this release lacks
        # Not imported: idempotency keys lapse, listings are replaced by created_at, a malformed node.
        {"pk": "D#run-1#x", "sk": "KEY", "kind": "dedupe", "node_id": ACME},
        {"pk": "L#organization", "sk": f"2026-09-01#{ACME}", "kind": "listing", "node_id": ACME},
        {"pk": "N#broken", "sk": "META", "kind": "node"},
    ]:
        t.put_item(Item=item)
    return t


@pytest.fixture
def ctx(cypher: Any, ops_table: Any, clock: FixedClock, table: Any) -> TestContext:
    c = TestContext(cypher, ops_table, clock)
    c.settings = replace(c.settings, legacy_graph_table="air-1-0-graph")
    c.legacy_import = LegacyGraphImport(table, cypher, clock, ops_table=ops_table)
    return c


def _seed_log(caplog: pytest.LogCaptureFixture) -> dict[str, Any]:
    (line,) = [json.loads(r.getMessage()) for r in caplog.records if '"event": "seed"' in r.getMessage()]
    caplog.clear()
    out: dict[str, Any] = line
    return out


def test_the_seed_imports_nodes_keys_and_edges_as_1_0_had_them(
    ctx: TestContext, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger=workers.log.name):
        workers.seed({}, None, ctx)
    report = _seed_log(caplog)["graph_imported"]
    assert report["nodes"] == 3 and report["keys"] == 3 and report["edges"] == 2 and report["finished"]
    assert "N#broken" in report["skipped"]
    assert [s for s in report["skipped"] if s.startswith("1 about edges to missing nodes (page from E#")]
    assert any(s.endswith(f"|E#uses#{BOLT}") for s in report["skipped"])  # the unknown "teleports_to"

    acme = ctx.graph.get(ACME)
    assert (acme.title, acme.version, acme.created_at, acme.created_by) == (
        "Acme Motors",
        3,
        "2026-09-01T00:00:00.000Z",
        "u-editor",
    )
    assert acme.attributes == {"hq": "Detroit", "rank": 1.5} and acme.aliases == ("Acme",)
    assert (acme.in_degree, acme.out_degree) == (1, 1)  # counted from the edges, not the 1.0 counters
    assert acme.fetched
    assert acme.stamped is False  # 1.0 never stamped it: still unknown, never declared public (SR2-01)
    bolt = ctx.graph.get(BOLT)
    assert bolt.private and bolt.stamped
    fact = ctx.graph.get(FACT)
    assert fact.evidence_url == "https://news.example.com/a" and fact.confidence == 0.8
    # The name keys work: both spellings find Acme, and a new write of the name reuses it.
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "ACME") == acme
    again, created = ctx.graph.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme Motors"), "u")
    assert again.id == ACME and not created
    (partner,) = [e for e in ctx.graph.edges(ACME, limit=None) if e.type is EdgeType.PARTNERS_WITH]
    assert (partner.target, partner.confidence, partner.run_id) == (BOLT, 0.9, "run-1")
    # Each imported node is in the outbox, so the indexer puts it in the search index.
    assert {c["node_id"] for c in ctx.graph.pending_changes()} == {ACME, BOLT, FACT}
    ctx.reindex()
    assert [h.node.id for h in ctx.search.search_result("Acme Motors", limit=5).hits][:1] == [ACME]


def test_the_import_runs_once_and_never_overwrites_what_neptune_has(
    ctx: TestContext, caplog: pytest.LogCaptureFixture
) -> None:
    # Something the new release wrote first is kept: the import only fills what is missing.
    ctx.cypher.run(
        "CREATE (n:V:Node {`~id`: $id}) SET n += $p",
        {"id": BOLT, "p": {"id": BOLT, "type": "organization", "title": "Bolt (new)", "version": 7}},
    )
    with caplog.at_level(logging.INFO, logger=workers.log.name):
        workers.seed({}, None, ctx)
        assert _seed_log(caplog)["graph_imported"]["nodes"] == 2
        assert ctx.graph.get(BOLT).title == "Bolt (new)" and ctx.graph.get(BOLT).version == 7
        changes = len(ctx.graph.pending_changes())
        workers.seed({}, None, ctx)  # the next deploy: both passes are marked done, the table is not read
        assert _seed_log(caplog)["graph_imported"] is None
    assert len(ctx.graph.pending_changes()) == changes
    marks = [
        ctx.ops_table.get_item(Key={"pk": f"MIGRATION#import_graph_{p}:air-1-0-graph", "sk": "DONE"})
        for p in ("nodes", "edges")
    ]
    assert all("Item" in m for m in marks)


def test_an_import_that_runs_out_of_time_resumes_where_it_stopped(
    ctx: TestContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from insights_radar.core.dynamo import MigrationLedger

    monkeypatch.setattr(legacy, "PAGE", 2)
    ledger = MigrationLedger(ctx.ops_table)
    budget = iter([True, False])  # one page, then out of time
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: next(budget, False), "air-1-0-graph")
    assert out is not None and not out["finished"]
    assert ledger.cursor("import_graph_nodes:air-1-0-graph:v1") is not None  # its place is kept
    assert ctx.graph.edges(ACME, limit=None) == []  # edges wait for every node
    # Out of time before a pass starts: nothing is read.
    assert legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: False, "air-1-0-graph") == {
        "nodes": 0,
        "keys": 0,
        "edges": 0,
        "skipped": [],
        "finished": False,
    }
    # The next deploys finish the nodes, then the edges, then stop for good.
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["edges"] == 2
    # The done mark counts every run that worked on the pass, not the last one's rows (code review 72418f2 #5).
    mark = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"})["Item"]
    assert mark["runs"] == 2 and mark["nodes"] == 3  # ACME, BOLT and FACT, over both runs
    assert ctx.graph.get(FACT).out_degree == 1
    assert legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph") is None


_LEASE = {"pk": "MIGRATION#import_graph_lease:air-1-0-graph", "sk": "LEASE"}


def test_a_seed_run_that_finds_the_import_lease_held_imports_nothing(ctx: TestContext) -> None:
    # Code and security review 15ed8a77: two Seed runs never import at once.
    from insights_radar.core.dynamo import MigrationLedger

    now = int(ctx.legacy_import.now().timestamp())
    ctx.ops_table.put_item(Item={**_LEASE, "owner": "L#other", "expires": now + 60})
    ledger = MigrationLedger(ctx.ops_table)
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["busy"] and not out["finished"] and out["nodes"] == 0
    assert ctx.cypher.run("MATCH (n:V:Node) RETURN count(n) AS c")[0]["c"] == 0
    assert ctx.ops_table.get_item(Key=_LEASE)["Item"]["owner"] == "L#other"  # not released by this run
    # A lease past its expiry belongs to a run that died: the next run takes it, imports and frees it.
    ctx.ops_table.put_item(Item={**_LEASE, "owner": "L#other", "expires": now - 1})
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["nodes"] == 3
    assert "Item" not in ctx.ops_table.get_item(Key=_LEASE)


def test_a_run_whose_lease_was_taken_stops_after_its_page(ctx: TestContext, monkeypatch: pytest.MonkeyPatch) -> None:
    from insights_radar.core.dynamo import MigrationLedger

    monkeypatch.setattr(legacy, "PAGE", 2)
    ledger = MigrationLedger(ctx.ops_table)
    pages: list[int] = []

    def other_run_takes_it() -> bool:
        pages.append(1)
        if len(pages) == 2:  # after the first page
            ctx.ops_table.put_item(Item={**_LEASE, "owner": "L#other", "expires": 2**40})
        return True

    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, other_run_takes_it, "air-1-0-graph")
    assert out is not None and not out["finished"] and len(pages) == 2  # before the pass, then after its first page
    assert ledger.cursor("import_graph_nodes:air-1-0-graph:v1") is not None
    assert ctx.ops_table.get_item(Key=_LEASE)["Item"]["owner"] == "L#other"


def test_the_import_lease_is_freed_when_a_pass_raises(ctx: TestContext, monkeypatch: pytest.MonkeyPatch) -> None:
    from insights_radar.core.dynamo import MigrationLedger

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("neptune busy")

    monkeypatch.setattr(ctx.legacy_import, "nodes", boom)
    with pytest.raises(RuntimeError):
        legacy.run_import(
            ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph"
        )
    assert "Item" not in ctx.ops_table.get_item(Key=_LEASE)


def test_a_pass_that_raises_part_way_still_counts_the_pages_it_wrote(
    ctx: TestContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review e82ca5c #4: the totals were written only after the pass returned, so a later page that
    # raised lost the counts of the pages already recorded.
    from insights_radar.core.dynamo import MigrationLedger

    monkeypatch.setattr(legacy, "PAGE", 2)
    table = ctx.legacy_import._table
    real_scan = table.scan
    seen = {"node": False}

    def flaky_scan(**kw: object) -> object:
        # The page after the first one that held a node fails (a scan page can hold only filtered-out items).
        if seen["node"]:
            raise RuntimeError("Neptune busy")
        page = real_scan(**kw)
        seen["node"] = any(i.get("kind") == "node" for i in page.get("Items", []))
        return page

    monkeypatch.setattr(table, "scan", flaky_scan)
    ledger = MigrationLedger(ctx.ops_table)
    with pytest.raises(RuntimeError, match="Neptune busy"):
        legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    total = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "TOTAL"})["Item"]
    assert total["runs"] == 1 and total["nodes"] + total["keys"] >= 1  # the recorded pages are counted
    monkeypatch.setattr(table, "scan", real_scan)
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"]
    mark = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"})["Item"]
    assert mark["nodes"] == 3 and mark["keys"] == total["keys"]  # nothing counted twice or lost


def test_a_failure_to_add_the_totals_does_not_hide_the_import_error(
    ctx: TestContext, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Code review 0ce1412 #3: the totals' own DynamoDB error replaced the import's real one.
    def neptune_busy(*_a: object, **_k: object) -> object:
        raise RuntimeError("Neptune busy")

    def throttled(*_a: object, **_k: object) -> object:
        raise RuntimeError("ProvisionedThroughputExceeded")

    monkeypatch.setattr(ctx.legacy_import._table, "scan", neptune_busy)
    monkeypatch.setattr(legacy, "_add_totals", throttled)
    with caplog.at_level(logging.ERROR, logger=legacy.log.name), pytest.raises(RuntimeError, match="Neptune busy"):
        legacy.run_import(
            ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph"
        )
    assert any("could not add the nodes pass's totals" in r.getMessage() for r in caplog.records)


def test_totals_that_cannot_be_added_after_a_clean_pass_still_fail_the_run(
    ctx: TestContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    def throttled(*_a: object, **_k: object) -> object:
        raise RuntimeError("ProvisionedThroughputExceeded")

    monkeypatch.setattr(legacy, "_add_totals", throttled)
    with pytest.raises(RuntimeError, match="ProvisionedThroughputExceeded"):
        legacy.run_import(
            ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph"
        )


def test_a_node_of_an_unknown_or_mismatched_type_is_reported_not_imported(ctx: TestContext, table: Any) -> None:
    # Code review 0ce1412 #2: one such vertex made every read that included it fail.
    odd = "organization/0190a000-0000-7000-8000-000000000009"
    table.put_item(Item=_node(odd, "Odd Co", type="spaceship", gsi1pk="T#spaceship"))
    table.put_item(Item=_node(f"fact/{odd.split('/')[1]}", "Wrong prefix", type="organization"))
    out = legacy.run_import(
        ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph"
    )
    assert out is not None and out["finished"] and out["nodes"] == 3
    assert f"N#{odd}" in out["skipped"] and f"N#fact/{odd.split('/')[1]}" in out["skipped"]
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "Acme Motors") is not None


def test_releasing_the_gate_with_no_1_0_table_sends_no_null_parameter(ctx: TestContext) -> None:
    # Code review 0ce1412 #1: a fresh install sent $t = null on every Seed run.
    sent: list[dict[str, Any]] = []
    real = ctx.cypher.run

    def spy(query: str, params: dict[str, Any] | None = None) -> Any:
        sent.append(dict(params or {}))
        return real(query, params or {})

    ctx.cypher.run = spy  # type: ignore[method-assign]
    ctx.graph.release_import_gate(None)
    ctx.graph.release_import_gate("air-1-0-graph")
    # The mark clean-up after each adds queries with no parameters (code review 83214ad #5).
    assert all(None not in p.values() for p in sent) and [p for p in sent if p] == [{"t": "air-1-0-graph"}]


def test_a_name_the_live_app_took_during_the_import_is_reported_not_duplicated_silently(ctx: TestContext) -> None:
    # Code review 16ba76e #2: someone creates "Acme Motors" in 2.0 before the import reaches 1.0's Acme.
    live, created = ctx.graph.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme Motors"), "user:1")
    assert created
    out = legacy.run_import(
        ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph"
    )
    assert out is not None and out["finished"]
    clashes = [s for s in out["skipped"] if "merge them" in s]
    assert clashes == [
        f"K#organization#{NameNormalizer.key('Acme Motors')} names {live.id}, not 1.0 node {ACME}: merge them"
    ]
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "Acme Motors") == ctx.graph.get(live.id)
    assert ctx.graph.get(ACME).title == "Acme Motors"  # imported, for the operator to merge
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "Acme") == ctx.graph.get(ACME)  # its other name is its own


def test_a_delete_the_sweep_dropped_before_the_import_is_queued_again(ctx: TestContext, table: Any) -> None:
    # Code review ddb340c #1: the sweep found the 1.0 node missing from the empty graph and dequeued it.
    from insights_radar.graph.moderation import QUEUE_PK

    assert legacy.DELETE_QUEUE_PK == QUEUE_PK
    table.put_item(Item=_node(GONE, "Gone Ltd", deleting=True))
    ctx.cypher.run(  # a live node of a flagged id the import does not overwrite is never queued
        "CREATE (n:V:Node {`~id`: $id}) SET n += $p",
        {"id": BOLT, "p": {"id": BOLT, "type": "organization", "title": "Bolt (new)", "version": 1}},
    )
    table.put_item(Item=_node(BOLT, "Bolt Energy", deleting=True))
    legacy.run_import(ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph")
    queued = ctx.ops_table.get_item(Key={"pk": QUEUE_PK, "sk": GONE})["Item"]
    assert queued["requested_by"] == "system:import" and queued["title"] == "Gone Ltd"
    assert "Item" not in ctx.ops_table.get_item(Key={"pk": QUEUE_PK, "sk": BOLT})
    assert "Item" not in ctx.ops_table.get_item(Key={"pk": QUEUE_PK, "sk": ACME})


def test_marks_left_by_an_import_into_another_graph_are_not_trusted(ctx: TestContext) -> None:
    # Code review ddb340c #2: an update rolled back and made the cluster again; DONE said there was nothing to do.
    ledger = MigrationLedger(ctx.ops_table)
    first = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert first is not None and first["finished"] and first["nodes"] == 3
    assert legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph") is None
    ctx.cypher.run("MATCH (n) DETACH DELETE n", {})  # a new, empty cluster; the ops table is retained
    again = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert again is not None and again["finished"] and again["nodes"] == 3 and again["edges"] == 2
    mark = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"})["Item"]
    assert mark["runs"] == 1 and mark["nodes"] == 3  # counted afresh for this graph


def test_a_problem_reported_again_by_a_later_run_is_counted_once(ctx: TestContext) -> None:
    # Code review ddb340c #5: a page a resumed run read again added its problems to the totals again.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.ops_table.put_item(
        Item={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "TOTAL", "skipped": {"N#broken"}, "v": 2}
    )
    legacy.run_import(ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph")
    mark = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"})["Item"]
    assert mark["skipped_count"] == 0 and mark["skipped"] == ["N#broken"]


def test_the_edges_pass_resumes_after_the_nodes_pass_is_done(ctx: TestContext) -> None:
    from insights_radar.core.dynamo import MigrationLedger

    ledger = MigrationLedger(ctx.ops_table)
    budget = iter([True, False])  # time for the nodes pass (one page), none left for the edges
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: next(budget, False), "air-1-0-graph")
    assert out is not None and not out["finished"] and out["nodes"] == 3 and out["edges"] == 0
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["nodes"] == 0 and out["edges"] == 2


def test_a_node_1_0_was_deleting_is_finished_by_the_next_sweep(ctx: TestContext, table: Any) -> None:
    table.put_item(Item=_node(GONE, "Gone Ltd", deleting=True))
    workers.seed({}, None, ctx)
    assert ctx.graph.is_deleting(GONE)
    # The edge 1.0 had to it is not linked to a node being deleted (code review 3704886 #2): the sweep's delete
    # would have taken it anyway.
    assert ctx.graph.get(GONE).in_degree == 0


def test_a_merge_that_stopped_in_1_0_can_be_run_again(ctx: TestContext, table: Any) -> None:
    # Code review 64c647c #3: 1.0's merge claim set deleting on the duplicate; kept, it blocked every merge.
    claim = {"merge_claim": "tok-1", "merge_at": "2026-09-04T00:00:00.000Z"}
    table.put_item(Item=_node(GONE, "Gone Ltd", deleting=True, **claim))
    table.put_item(Item=_node(BOLT, "Bolt Inc", merge_target="tok-1", merge_at=claim["merge_at"]))
    workers.seed({}, None, ctx)
    assert not ctx.graph.is_deleting(GONE)
    done = ctx.graph.merge_entity(GONE, BOLT, "u-admin", apply=True)
    assert done and ctx.graph.get(BOLT).in_degree >= 1  # the edge to the duplicate moved to the kept entity


def test_an_edges_pass_read_again_counts_only_the_edges_it_made(ctx: TestContext) -> None:
    # Code review 3286fc3 #7: a resumed pass re-reads a page whose edges are already in; they are not counted twice.
    report = ctx.legacy_import.edges(ctx.legacy_import.nodes(legacy.ImportReport()))
    assert report.edges == 2
    again = ctx.legacy_import.edges(legacy.ImportReport())

    def lost(r: legacy.ImportReport) -> list[str]:
        return [s for s in r.skipped if "missing nodes" in s]

    assert again.edges == 0 and lost(again) == lost(report) and len(lost(report)) == 1  # the same entry


def test_a_merge_waits_for_the_import_to_bring_in_the_edges(ctx: TestContext) -> None:
    # Code review cdba815 #2: a merge between the passes moved no edges, and the edge pass then skipped them all.
    from insights_radar.core.errors import ConflictError

    ledger = MigrationLedger(ctx.ops_table)
    budget = iter([True, False])  # the nodes pass, then out of time
    legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: next(budget, False), "air-1-0-graph")
    assert ctx.graph.merge_entity(BOLT, ACME, "u-admin")  # a dry run still answers
    with pytest.raises(ConflictError, match=r"1\.0 graph import"):
        ctx.graph.merge_entity(BOLT, ACME, "u-admin", apply=True)
    assert not ctx.graph.is_deleting(BOLT)
    legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert ctx.graph.merge_entity(BOLT, ACME, "u-admin", apply=True)


def test_an_import_no_longer_configured_stops_holding_merges(ctx: TestContext) -> None:
    # Code review 0fa605c #1: an unfinished import whose table is no longer configured is never finished by a
    # Seed; its gate goes, while the configured table's unfinished import keeps its own.
    from insights_radar.core.errors import ConflictError

    ledger = MigrationLedger(ctx.ops_table)
    budget = iter([True, False])
    legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: next(budget, False), "air-1-0-graph")
    ctx.graph.release_import_gate("air-1-0-graph")
    with pytest.raises(ConflictError, match=r"1\.0 graph import"):
        ctx.graph.merge_entity(BOLT, ACME, "u-admin", apply=True)
    ctx.graph.release_import_gate(None)
    assert ctx.graph.merge_entity(BOLT, ACME, "u-admin", apply=True)


def test_a_marker_without_the_gate_never_holds_merges(ctx: TestContext) -> None:
    # A graph an earlier build imported carries a marker with no pending flag.
    legacy.run_import(ctx.ops_table, MigrationLedger(ctx.ops_table), ctx.legacy_import, lambda: True, "air-1-0-graph")
    ctx.cypher.run("CREATE (m:V:ImportMark {`~id`: 'IMPORT#old'}) SET m.table = 'old'", {})
    assert ctx.graph.merge_entity(BOLT, ACME, "u-admin", apply=True)


def test_a_node_deleted_while_the_import_is_unfinished_is_not_brought_back(ctx: TestContext) -> None:
    # Code review c71b334 #3: a rerun of a page re-created a node deleted in 2.0 since it was first read.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(BOLT)
    ctx.legacy_import.nodes(legacy.ImportReport())  # the same pages again, as after a timed-out Seed
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)
    assert not ctx.cypher.run("MATCH (k:V:NameKey) WHERE k.node_id = $id RETURN 1 AS ok", {"id": BOLT})
    ctx.legacy_import.mark_finished("air-1-0-graph")
    assert not ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})  # the marks go with the import


def test_delete_if_unlinked_leaves_a_node_the_import_has_not_checked_and_marks_nothing(ctx: TestContext) -> None:
    # Code review 6fefba4 #1, 6cbfefc #1: a page failed before its check, so ACME keeps its flag. Run cleanup
    # must neither delete it nor mark it, or the rerun's check would delete a node the app may have linked.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": ACME})
    assert not ctx.graph.delete_if_unlinked(ctx.graph.get(ACME))
    assert not ctx.cypher.run("MATCH (g:V:Gone {`~id`: $g}) RETURN 1 AS ok", {"g": f"GONE#{ACME}"})
    ctx.legacy_import.nodes(legacy.ImportReport())  # the rerun checks it: no mark, so it stays and is checked
    assert ctx.graph.get(ACME).id == ACME
    assert not ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL RETURN 1 AS ok", {"id": ACME}
    )
    assert ctx.graph.delete_if_unlinked(ctx.graph.get(ACME))  # checked and unlinked here, so now it goes


def test_a_node_made_by_a_failed_page_and_deleted_since_goes_on_the_rerun(ctx: TestContext) -> None:
    # Security review 1d6b7b9 #1: the MERGE made the node again after a delete, and the page failed before its
    # check. The mark is there, so the rerun deletes it.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    ctx.graph._mark_gone(BOLT)
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_a_node_deleted_by_the_app_stays_gone_with_its_key_on_the_rerun(ctx: TestContext) -> None:
    # Code review aa54c2e #5, 8a84470 #4: a real delete(), then a rerun, which skips the marked node.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(ACME)
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(ACME)
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "Acme Motors") is None


def _fail_the_delete(ctx: TestContext, monkeypatch: Any, *, after_it_ran: bool) -> list[str]:
    """Make delete()'s DETACH DELETE raise, before it runs or after it ran (a client timeout)."""
    real = ctx.graph._run
    failed: list[str] = []

    def failing(query: str, **params: Any) -> Any:
        if " DETACH DELETE n " in query and "merge_into" not in query and "UNWIND" not in query:
            failed.append(query)
            if after_it_ran:
                real(query, **params)
            raise RuntimeError("delete failed")
        return real(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", failing)
    return failed


def _gone_mark(ctx: TestContext, node_id: str) -> bool:
    return bool(ctx.cypher.run("MATCH (g:V:Gone {`~id`: $g}) RETURN 1 AS ok", {"g": f"GONE#{node_id}"}))


def test_a_failed_delete_of_an_unchecked_node_keeps_the_node_through_the_rerun(
    ctx: TestContext, monkeypatch: Any
) -> None:
    # Code review aa54c2e #1, 8a84470 #1: the delete raised, so the node stays in use and the rerun must not
    # delete it; the mark stays, and the node is marked checked instead.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    failed = _fail_the_delete(ctx, monkeypatch, after_it_ran=False)
    with pytest.raises(RuntimeError):
        ctx.graph.delete(BOLT)
    assert len(failed) == 1
    monkeypatch.undo()
    assert _gone_mark(ctx, BOLT)
    assert not ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL OR n._del IS NOT NULL RETURN 1 AS ok",
        {"id": BOLT},
    )
    ctx.legacy_import.nodes(legacy.ImportReport())
    assert ctx.graph.get(BOLT).id == BOLT


def test_a_delete_that_raised_after_it_ran_is_not_undone_by_the_rerun(ctx: TestContext, monkeypatch: Any) -> None:
    # Code review 8a84470 #1, security review 8a84470 #1(a): a client timeout after the server deleted the node.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    failed = _fail_the_delete(ctx, monkeypatch, after_it_ran=True)
    with pytest.raises(RuntimeError):
        ctx.graph.delete(BOLT)
    assert len(failed) == 1
    monkeypatch.undo()
    assert _gone_mark(ctx, BOLT)
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_the_import_leaves_a_node_another_run_checked_after_this_one_read_it(
    ctx: TestContext, monkeypatch: Any
) -> None:
    # Security review aa54c2e #1, code review 8a84470 #3: the delete query itself rechecks _unchecked.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    ctx.graph._mark_gone(BOLT)
    real = ctx.legacy_import._batched
    seen: list[str] = []

    def other_run_checks_first(query: str, rows: Any, *args: Any, **kwargs: Any) -> Any:
        if "DETACH DELETE n" in query and rows:
            seen.append(query)
            ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) REMOVE n._unchecked", {"id": BOLT})
        return real(query, rows, *args, **kwargs)

    monkeypatch.setattr(ctx.legacy_import, "_batched", other_run_checks_first)
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    assert seen
    assert report.nodes == 0  # security review d29bee0 #5: nothing made, nothing deleted
    assert ctx.graph.get(BOLT).id == BOLT


def test_a_copy_the_import_made_after_a_timed_out_delete_still_goes(ctx: TestContext, monkeypatch: Any) -> None:
    # Security review d29bee0 #1: the delete went through, the import's MERGE made the node again (unchecked),
    # then the client timed out. The failed delete must not mark that copy checked; the import's check deletes it.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    real = ctx.graph._run

    def deleted_then_made_again(query: str, **params: Any) -> Any:
        if " DETACH DELETE n " in query and "merge_into" not in query:
            real(query, **params)
            ctx.cypher.run("CREATE (:V:Node {`~id`: $id, _unchecked: 'C#copy'})", {"id": BOLT})  # the import's MERGE
            raise RuntimeError("delete failed")
        return real(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", deleted_then_made_again)
    with pytest.raises(RuntimeError):
        ctx.graph.delete(BOLT)
    monkeypatch.undo()
    assert ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL RETURN 1 AS ok", {"id": BOLT})
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_a_copy_another_run_made_after_this_run_read_the_page_still_goes(ctx: TestContext, monkeypatch: Any) -> None:
    # Security review c47a32f6 #1: run A reads the node unmarked; a delete then removes it and run B's MERGE makes
    # a copy with its own token, and B dies before its check. A's token-gated REMOVE misses the copy, so A must
    # check the page again before it moves the cursor on.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = 'C#first'", {"id": BOLT})
    real = ctx.legacy_import._batched
    done: list[str] = []

    def deleted_and_copied_before_the_remove(query: str, rows: Any, *args: Any, **kwargs: Any) -> Any:
        if not done and "REMOVE n._unchecked" in query and any(r["id"] == BOLT for r in rows):
            done.append(query)
            ctx.graph._mark_gone(BOLT)
            ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) DETACH DELETE n", {"id": BOLT})
            ctx.cypher.run("CREATE (:V:Node {`~id`: $id, _unchecked: 'C#copy'})", {"id": BOLT})  # run B's MERGE
        return real(query, rows, *args, **kwargs)

    monkeypatch.setattr(ctx.legacy_import, "_batched", deleted_and_copied_before_the_remove)
    ctx.legacy_import.nodes(legacy.ImportReport())
    assert done and "_del IS NOT NULL" not in done[0]
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_a_page_whose_copies_keep_changing_raises_so_it_runs_again(ctx: TestContext, monkeypatch: Any) -> None:
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    calls: list[int] = []

    def always_a_new_copy(ids: list[str]) -> dict[str, Any]:
        calls.append(1)
        return {BOLT: f"C#copy{len(calls)}"}

    monkeypatch.setattr(ctx.legacy_import, "_unchecked", always_a_new_copy)
    with pytest.raises(RuntimeError, match="still unchecked"):
        ctx.legacy_import.nodes(legacy.ImportReport())
    assert len(calls) == legacy.CHECKS


def test_a_failed_delete_whose_cleanup_fails_too_raises_the_delete_error(
    ctx: TestContext, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # Security review d29bee0 #4: the original error is raised, and the cleanup's failure is logged.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    real = ctx.graph._run

    def both_fail(query: str, **params: Any) -> Any:
        if " DETACH DELETE n " in query and "merge_into" not in query:
            raise RuntimeError("delete failed")
        if "REMOVE n._unchecked, n._del" in query:
            raise ConnectionError("cleanup failed")
        return real(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", both_fail)
    with pytest.raises(RuntimeError, match="delete failed"):
        ctx.graph.delete(BOLT)
    assert f"could not mark {BOLT} checked" in caplog.text
    monkeypatch.undo()
    # The accepted end state (code review 7470fd9 #5): still unchecked with its mark, so it goes on the rerun.
    assert _gone_mark(ctx, BOLT)
    assert ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL RETURN 1 AS ok", {"id": BOLT})


def test_the_import_leaves_a_node_a_delete_stamped_to_that_delete(ctx: TestContext) -> None:
    # Security review 7470fd9 #1: a delete stamped the node and died (or has not run its cleanup yet) before the
    # import's check. The import must not delete a node the delete may have left in use; it marks it checked.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true, n._del = 'C#stamp'", {"id": BOLT})
    ctx.graph._mark_gone(BOLT)
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    assert report.nodes == 0
    assert ctx.graph.get(BOLT).id == BOLT
    assert not ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL OR n._del IS NOT NULL RETURN 1 AS ok",
        {"id": BOLT},
    )


def test_a_second_delete_cannot_stamp_the_copy_made_after_the_first_went_through(
    ctx: TestContext, monkeypatch: Any
) -> None:
    # Code review 87eface #1: D2 read the node, D1 deleted it, the import made a copy; D2's stamp and cleanup
    # name the token of the node D2 read, so they miss the copy, and the import's check deletes it.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = 'C#first'", {"id": BOLT})
    real = ctx.graph._run

    def first_delete_and_copy_in_between(query: str, **params: Any) -> Any:
        out = real(query, **params)
        if query.startswith("MATCH (g:V:Gone"):  # D2's reads are done
            ctx.cypher.run("MERGE (:V:Gone {`~id`: $g})", {"g": f"GONE#{BOLT}"})  # D1's mark
            ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) DETACH DELETE n", {"id": BOLT})  # D1's delete
            ctx.cypher.run("CREATE (:V:Node {`~id`: $id, _unchecked: 'C#copy'})", {"id": BOLT})  # the MERGE
        return out

    def d2_fails(query: str, **params: Any) -> Any:
        if " DETACH DELETE n " in query and "merge_into" not in query:
            raise RuntimeError("delete failed")
        return first_delete_and_copy_in_between(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", d2_fails)
    with pytest.raises(RuntimeError):
        ctx.graph.delete(BOLT)
    monkeypatch.undo()
    assert ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked = 'C#copy' AND n._del IS NULL RETURN 1 AS ok", {"id": BOLT}
    )
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_a_failed_delete_of_the_copy_made_after_a_delete_leaves_it_to_the_import(
    ctx: TestContext, monkeypatch: Any
) -> None:
    # Code review 90f3a6e #1: D1 deleted the node, the import made a copy, D2 read the copy and failed. The copy
    # carries D1's mark, so D2 does not stamp it or mark it checked; the import's check deletes it.
    from insights_radar.core.errors import NotFoundError

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph._mark_gone(BOLT)  # D1's mark; D1's delete and the copy:
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = 'C#copy'", {"id": BOLT})
    failed = _fail_the_delete(ctx, monkeypatch, after_it_ran=False)
    with pytest.raises(RuntimeError):
        ctx.graph.delete(BOLT)
    assert len(failed) == 1
    monkeypatch.undo()
    assert ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked = 'C#copy' AND n._del IS NULL RETURN 1 AS ok", {"id": BOLT}
    )
    ctx.legacy_import.nodes(legacy.ImportReport())
    with pytest.raises(NotFoundError):
        ctx.graph.get(BOLT)


def test_a_delete_whose_stamp_fails_leaves_the_node_checked(ctx: TestContext, monkeypatch: Any) -> None:
    # Code review 7470fd9 #1: the stamp itself raised, so the delete was never sent and the node must stay.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    real = ctx.graph._run

    def stamp_fails(query: str, **params: Any) -> Any:
        if "SET n._del" in query:
            raise RuntimeError("stamp failed")
        return real(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", stamp_fails)
    with pytest.raises(RuntimeError, match="stamp failed"):
        ctx.graph.delete(BOLT)
    monkeypatch.undo()
    assert not ctx.cypher.run(
        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL OR n._del IS NOT NULL RETURN 1 AS ok",
        {"id": BOLT},
    )
    ctx.legacy_import.nodes(legacy.ImportReport())
    assert ctx.graph.get(BOLT).id == BOLT


def test_a_delete_whose_stamp_and_cleanup_both_fail_logs_and_raises(
    ctx: TestContext, monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    # The node stays unchecked (the import's check then decides it), and the stamp's error reaches the caller.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $id}) SET n._unchecked = true", {"id": BOLT})
    real = ctx.graph._run

    def both_fail(query: str, **params: Any) -> Any:
        if "SET n._del" in query or "REMOVE n._unchecked, n._del" in query:
            raise RuntimeError("graph down")
        return real(query, **params)

    monkeypatch.setattr(ctx.graph, "_run", both_fail)
    with pytest.raises(RuntimeError, match="graph down"):
        ctx.graph.delete(BOLT)
    assert f"could not mark {BOLT} checked" in caplog.text


def test_a_lease_release_that_fails_is_logged(ctx: TestContext, caplog: pytest.LogCaptureFixture) -> None:
    # The lease expires by itself, so a failed release never stops the Seed.
    lease = legacy._Lease(ctx.ops_table, "air-1-0-graph", ctx.legacy_import)
    assert lease.take()

    class Down:
        meta = ctx.ops_table.meta

        def delete_item(self, **kwargs: Any) -> None:
            raise RuntimeError("table down")

    lease._t = Down()
    lease.release()
    assert "could not release the import lease" in caplog.text


def test_a_delete_with_no_import_running_leaves_no_mark(ctx: TestContext) -> None:
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(BOLT)
    assert not ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})


def test_a_delete_that_failed_during_the_import_keeps_the_entitys_name(ctx: TestContext, monkeypatch: Any) -> None:
    # Code review 83214ad #2: the mark of a delete that did not happen dropped the live entity's name key.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (k:V:NameKey) WHERE k.node_id = $id DETACH DELETE k", {"id": ACME})  # as if not yet read
    ctx.cypher.run("MERGE (:V:Gone {`~id`: $g})", {"g": f"GONE#{ACME}"})  # left by a delete that failed
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    assert ctx.graph.find_entity(NodeType.ORGANIZATION, "Acme Motors") == ctx.graph.get(ACME)
    assert not [s for s in report.skipped if "merge them" in s]


def test_a_deleted_entitys_old_name_taken_again_is_not_a_clash(ctx: TestContext) -> None:
    # Code review 83214ad #6: the import told the operator to merge an entity deleted on purpose.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(ACME)
    ctx.graph.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme Motors"), "user:u-a")
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    assert not [s for s in report.skipped if "merge them" in s]


def test_dropping_an_unconfigured_import_gate_drops_its_delete_marks(ctx: TestContext) -> None:
    # Code review 83214ad #5: the marks outlived an import no Seed will ever finish.
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(BOLT)
    assert ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})
    ctx.graph.release_import_gate(None)
    assert not ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})


def test_the_edge_pass_adds_no_link_to_a_node_being_deleted(ctx: TestContext) -> None:
    # Code review 3704886 #2: the pass linked a node whose delete had already read its links.
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.mark_deleting(BOLT)
    report = ctx.legacy_import.edges(report)
    assert not list(ctx.graph.edges(BOLT, limit=None))
    assert [s for s in report.skipped if "being deleted" in s]


def test_problems_past_the_kept_room_are_flagged_not_counted_again(ctx: TestContext, monkeypatch: Any) -> None:
    # Code review 3704886 #7: problems that did not fit were counted again by every resumed run.
    monkeypatch.setattr(legacy, "SKIPPED_KEPT", 1)
    mark = {"pk": "MIGRATION#import_graph_nodes:air-1-0-graph"}
    report = legacy.ImportReport()
    report.skipped += ["N#a", "N#b", "N#c"]
    legacy._add_totals(ctx.ops_table, mark, report, (0, 0, 0, 0))
    again = legacy._add_totals(ctx.ops_table, mark, report, (0, 0, 0, 0))
    assert again["skipped_count"] == 1 and again["skipped_more"] is True


def test_a_1_0_draft_of_an_idea_being_deleted_goes_with_it(ctx: TestContext, table: Any) -> None:
    # Code review 3704886 #2: not linked to its idea, the draft would be left behind without one.
    idea, draft = (
        "content_idea/0190a000-0000-7000-8000-0000000000a1",
        "content_draft/0190a000-0000-7000-8000-0000000000a2",
    )
    table.put_item(Item={**_node(idea, "Idea", deleting=True), "type": "content_idea", "module": "content"})
    table.put_item(Item={**_node(draft, "Draft"), "type": "content_draft", "module": "draft"})
    table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, draft))
    workers.seed({}, None, ctx)
    assert ctx.graph.is_deleting(draft)
    assert "Item" in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def test_a_flagged_1_0_draft_whose_queue_write_failed_is_queued_on_the_rerun(ctx: TestContext, table: Any) -> None:
    # Code review 1529b0d #2: once flagged, the draft was never returned again, so never queued.
    idea, draft = (
        "content_idea/0190a000-0000-7000-8000-0000000000b1",
        "content_draft/0190a000-0000-7000-8000-0000000000b2",
    )
    table.put_item(Item={**_node(idea, "Idea", deleting=True), "module": "content"})
    table.put_item(Item={**_node(draft, "Draft"), "module": "draft"})
    table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, draft))
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $d}) SET n.deleting = true", {"d": draft})  # flagged, queue write lost
    ctx.legacy_import.edges(report)
    assert "Item" in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def test_a_merge_duplicates_1_0_edges_are_imported_for_the_rerun(ctx: TestContext) -> None:
    # Code review 1529b0d #3: a merge's duplicate is not being deleted; its rerun moves the edges.
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $d}) SET n.deleting = true, n.merge_into = $t", {"d": BOLT, "t": ACME})
    report = ctx.legacy_import.edges(report)
    assert list(ctx.graph.edges(BOLT, limit=None))
    assert not [s for s in report.skipped if "being deleted" in s]


def test_without_an_ops_table_no_draft_is_flagged(ctx: TestContext, table: Any, cypher: Any, clock: Any) -> None:
    # Code review 1529b0d #5: flagged with nothing to queue it on, it was never removed.
    idea, draft = (
        "content_idea/0190a000-0000-7000-8000-0000000000c1",
        "content_draft/0190a000-0000-7000-8000-0000000000c2",
    )
    table.put_item(Item={**_node(idea, "Idea", deleting=True), "module": "content"})
    table.put_item(Item={**_node(draft, "Draft"), "module": "draft"})
    table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, draft))
    bare = LegacyGraphImport(table, cypher, clock)
    bare.edges(bare.nodes(legacy.ImportReport()))
    assert not ctx.graph.is_deleting(draft)


def test_an_edge_with_a_missing_end_is_reported_once(ctx: TestContext, table: Any) -> None:
    # Code review 1529b0d #6: it was reported as missing and again as being deleted.
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.mark_deleting(ACME)
    report = ctx.legacy_import.edges(report)
    missing = [s for s in report.skipped if "missing nodes" in s]
    held = [s for s in report.skipped if "being deleted" in s]
    assert missing and not any(s.split()[1] == m.split()[1] and "uses" in s for s in held for m in missing)


def test_a_1_0_draft_of_an_idea_deleted_during_the_import_goes_too(ctx: TestContext, table: Any) -> None:
    # Code review 0158793 #1: with its idea already deleted (only the delete mark left), the draft stayed live.
    idea, draft = (
        "content_idea/0190a000-0000-7000-8000-0000000000d1",
        "content_draft/0190a000-0000-7000-8000-0000000000d2",
    )
    table.put_item(Item={**_node(idea, "Idea"), "type": "content_idea", "module": "content"})
    table.put_item(Item={**_node(draft, "Draft"), "type": "content_draft", "module": "draft"})
    table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, draft))
    ctx.legacy_import.mark_graph("air-1-0-graph")
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(idea)  # before the edge pass: no link to its draft yet
    ctx.legacy_import.edges(report)
    assert ctx.graph.is_deleting(draft)
    assert "Item" in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def _idea_with_drafts(ctx: TestContext, table: Any, n: int, drafts: int) -> tuple[str, list[str]]:
    idea = f"content_idea/0190a000-0000-7000-8000-0000000001{n:02d}"
    ids = [f"content_draft/0190a000-0000-7000-8000-0000000002{n:01d}{i}" for i in range(drafts)]
    table.put_item(Item={**_node(idea, "Idea"), "type": "content_idea", "module": "content"})
    for d in ids:
        table.put_item(Item={**_node(d, "Draft " + d[-2:]), "type": "content_draft", "module": "draft"})
        table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, d))
    ctx.legacy_import.mark_graph("air-1-0-graph")
    return idea, ids


def test_every_draft_of_an_idea_deleted_during_the_import_goes(ctx: TestContext, table: Any) -> None:
    # Two drafts of one idea, read and flagged by the reads-then-write path.
    idea, drafts = _idea_with_drafts(ctx, table, 1, 2)
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(idea)
    ctx.legacy_import.edges(report)
    assert all(ctx.graph.is_deleting(d) for d in drafts)


def test_a_stale_delete_mark_on_an_idea_still_there_leaves_its_draft(ctx: TestContext, table: Any) -> None:
    # The old query's ``a IS NULL``: a mark on an idea the graph still holds changes nothing.
    idea, (draft,) = _idea_with_drafts(ctx, table, 2, 1)
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MERGE (:V:Gone {`~id`: $g})", {"g": f"GONE#{idea}"})
    ctx.legacy_import.edges(report)
    assert not ctx.graph.is_deleting(draft)
    assert "Item" not in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def test_a_draft_of_a_deleted_idea_held_by_a_merge_is_left_to_the_merge(ctx: TestContext, table: Any) -> None:
    idea, (draft,) = _idea_with_drafts(ctx, table, 3, 1)
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.graph.delete(idea)
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $d}) SET n.merge_into = $t", {"d": draft, "t": ACME})
    ctx.legacy_import.edges(report)
    assert "Item" not in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def test_problems_past_the_kept_room_are_said_in_the_done_mark_and_the_report(
    ctx: TestContext, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    # Code review a9dac6f #2: the overflow flag stayed on the totals item, so the floor read as the full count.
    monkeypatch.setattr(legacy, "SKIPPED_KEPT", 0)
    with caplog.at_level(logging.INFO, logger=workers.log.name):
        workers.seed({}, None, ctx)
    assert _seed_log(caplog)["graph_imported"]["skipped_more"] is True
    done = ctx.ops_table.get_item(
        Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"}, ConsistentRead=True
    )["Item"]
    assert done["skipped_more"] is True


def test_a_draft_held_by_a_merge_is_not_queued_by_the_import(ctx: TestContext, table: Any) -> None:
    # Code review a9dac6f #3: the import queued a node a merge still owned.
    idea, draft = (
        "content_idea/0190a000-0000-7000-8000-0000000000e1",
        "content_draft/0190a000-0000-7000-8000-0000000000e2",
    )
    table.put_item(Item={**_node(idea, "Idea", deleting=True), "type": "content_idea", "module": "content"})
    table.put_item(Item={**_node(draft, "Draft"), "type": "content_draft", "module": "draft"})
    table.put_item(Item=_edge(idea, EdgeType.HAS_DRAFT, draft))
    report = ctx.legacy_import.nodes(legacy.ImportReport())
    ctx.cypher.run("MATCH (n:V:Node {`~id`: $d}) SET n.deleting = true, n.merge_into = $t", {"d": draft, "t": ACME})
    ctx.legacy_import.edges(report)
    assert "Item" not in ctx.ops_table.get_item(Key={"pk": "GRAPHDELETE", "sk": draft}, ConsistentRead=True)


def test_delete_marks_are_kept_while_an_import_is_pending(ctx: TestContext) -> None:
    # Code review a9dac6f #7: a Seed starting between the check and the clearing lost its marks.
    ctx.cypher.run("MERGE (:V:Gone {`~id`: 'GONE#x'})", {})
    ctx.cypher.run("MERGE (m:V:ImportMark {`~id`: 'IMPORT#t'}) SET m.pending = true", {})
    legacy.clear_gone(ctx.cypher)
    assert ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})
    ctx.cypher.run("MATCH (m:V:ImportMark) REMOVE m.pending", {})
    legacy.clear_gone(ctx.cypher)
    assert not ctx.cypher.run("MATCH (g:V:Gone) RETURN 1 AS ok", {})


def test_a_pass_finished_on_an_earlier_run_still_says_its_problems_overflowed(
    ctx: TestContext, caplog: pytest.LogCaptureFixture, monkeypatch: Any
) -> None:
    # Code review 4d45f0b #6: only passes run in this invocation said skipped_more.
    monkeypatch.setattr(legacy, "SKIPPED_KEPT", 0)
    workers.seed({}, None, ctx)
    ctx.ops_table.delete_item(Key={"pk": "MIGRATION#import_graph_edges:air-1-0-graph", "sk": "DONE"})
    ctx.cypher.run("MATCH (m:V:ImportMark) SET m.pending = true", {})
    monkeypatch.setattr(legacy, "SKIPPED_KEPT", 1000)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=workers.log.name):
        workers.seed({}, None, ctx)
    assert _seed_log(caplog)["graph_imported"]["skipped_more"] is True


def _done(ctx: TestContext, name: str, **fields: Any) -> None:
    key = {"pk": f"MIGRATION#import_graph_{name}:air-1-0-graph", "sk": "DONE"}
    ctx.ops_table.put_item(Item={**key, "kind": "migration", "runs": 1, **fields})


def test_done_marks_of_an_import_that_wrote_no_nodes_are_not_trusted(ctx: TestContext) -> None:
    """Leo prod 2026-12-10: Neptune ran the old node MERGE as a no-op, so the marks said done with 0 nodes."""
    ledger = MigrationLedger(ctx.ops_table)
    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.mark_finished("air-1-0-graph")
    _done(ctx, "nodes", nodes=0, keys=3, edges=0)
    _done(ctx, "edges", nodes=0, keys=0, edges=0)
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["nodes"] == 3 and out["edges"] == 2
    mark = ctx.ops_table.get_item(Key={"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"})["Item"]
    assert mark["v"] == legacy.IMPORT_VERSION and mark["nodes"] == 3 and mark["runs"] == 1
    assert legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph") is None


@pytest.mark.parametrize("fields", [{"v": legacy.IMPORT_VERSION, "nodes": 0}, {"nodes": 3}, {"nodes": 0, "runs": None}])
def test_done_marks_with_a_version_or_with_nodes_are_trusted(ctx: TestContext, fields: dict[str, Any]) -> None:
    """The last case is a Dec 8-9 build's mark: it counted only its last run and has no ``runs``."""
    ctx.legacy_import.mark_graph("air-1-0-graph")
    _done(ctx, "nodes", keys=0, edges=0, **fields)
    if fields.get("runs", 1) is None:
        key = {"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "DONE"}
        ctx.ops_table.update_item(Key=key, UpdateExpression="REMOVE runs")
    _done(ctx, "edges", nodes=0, keys=0, edges=0, v=legacy.IMPORT_VERSION)
    ledger = MigrationLedger(ctx.ops_table)
    assert legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph") is None


def _pending(ctx: TestContext) -> Any:
    rows = ctx.cypher.run("MATCH (m:V:ImportMark {`~id`: $id}) RETURN m.pending AS p", {"id": "IMPORT#air-1-0-graph"})
    return rows[0]["p"] if rows else None


def test_a_reset_that_dies_partway_resets_again_with_the_merge_gate_up(ctx: TestContext) -> None:
    """Security review 72c9a8a5 #1: deleting the trigger first lost every 1.0 edge when the reset was cut short."""

    class Dies:
        def __init__(self, table: Any, after: int) -> None:
            self._t, self._left = table, after

        def delete_item(self, **kw: Any) -> Any:
            if kw["Key"]["pk"].startswith("MIGRATION#import_graph_lease:"):
                return self._t.delete_item(**kw)
            if self._left == 0:
                raise RuntimeError("throttled")
            self._left -= 1
            return self._t.delete_item(**kw)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._t, name)

    ctx.legacy_import.mark_graph("air-1-0-graph")
    ctx.legacy_import.mark_finished("air-1-0-graph")
    _done(ctx, "nodes", nodes=0, keys=3, edges=0)
    _done(ctx, "edges", nodes=0, keys=0, edges=0)
    ledger = MigrationLedger(ctx.ops_table)
    for after in range(6):  # each point the reset can stop at: 3 edges items, then 3 nodes items
        with pytest.raises(RuntimeError):
            legacy.run_import(Dies(ctx.ops_table, after), ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
        assert _pending(ctx) is True and legacy._stale_marks(ctx.ops_table, "air-1-0-graph")
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["nodes"] == 3 and out["edges"] == 2
    assert _pending(ctx) is None


def test_an_unfinished_pass_with_no_version_starts_again(ctx: TestContext) -> None:
    """Security review 72c9a8a5 #2: the pages before its cursor may have been read by the no-op query."""
    ctx.legacy_import.mark_graph("air-1-0-graph")
    key = {"pk": "MIGRATION#import_graph_nodes:air-1-0-graph", "sk": "TOTAL"}
    ctx.ops_table.put_item(Item={**key, "nodes": 0, "runs": 1})
    state = {"pk": "MIGRATION#import_graph_nodes:air-1-0-graph:v1", "sk": "STATE"}
    ctx.ops_table.put_item(Item={**state, "kind": "migration", "cursor": {"pk": "N#zzz", "sk": "META"}})
    assert legacy._stale_marks(ctx.ops_table, "air-1-0-graph")
    ledger = MigrationLedger(ctx.ops_table)
    out = legacy.run_import(ctx.ops_table, ledger, ctx.legacy_import, lambda: True, "air-1-0-graph")
    assert out is not None and out["finished"] and out["nodes"] == 3
    total = ctx.ops_table.get_item(Key=key)["Item"]
    assert total["v"] == legacy.IMPORT_VERSION and total["runs"] == 1
    ctx.ops_table.delete_item(Key={**key, "sk": "DONE"})  # a pass the fixed code started is trusted
    assert not legacy._stale_marks(ctx.ops_table, "air-1-0-graph")
