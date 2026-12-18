# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Storage failure paths: throttling, unexpected AWS errors and multi-page reads.

``Chaos`` wraps a moto table and makes chosen operations raise a ``ClientError`` with a given
code, or forces every query to return one item per page so pagination loops run.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import ConflictError, ServiceUnavailableError
from insights_radar.graph.model import Node
from insights_radar.graph.registry import EdgeType, NodeType
from insights_radar.graph.repository import GraphRepository
from insights_radar.modules.repository import ModuleRepository, ModuleRun, RunStatus
from insights_radar.modules.templates import builtin_modules
from tests.graph_faults import Faulty, drop_node

URL = "https://news.example.com/a"


def _error(code: str, op: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class _Client:
    def __init__(self, real: Any, fail: dict[str, str]) -> None:
        self._real, self._fail = real, fail

    def __getattr__(self, name: str) -> Any:
        if name in self._fail:
            code = self._fail[name]

            def raiser(**kw: Any) -> Any:
                raise _error(code, name)

            return raiser
        return getattr(self._real, name)


class _Meta:
    def __init__(self, real: Any, fail: dict[str, str]) -> None:
        self.client = _Client(real.client, fail)


class Chaos:
    def __init__(self, table: Any, fail: dict[str, str] | None = None, page: bool = False) -> None:
        self._t, self._fail, self._page = table, fail or {}, page
        self.meta = _Meta(table.meta, self._fail)

    def __getattr__(self, name: str) -> Any:
        if name in self._fail:
            code = self._fail[name]

            def raiser(**kw: Any) -> Any:
                raise _error(code, name)

            return raiser
        attr = getattr(self._t, name)
        if name == "query" and self._page:
            return lambda **kw: attr(**{**kw, "Limit": 1})
        return attr


THROTTLE = "ProvisionedThroughputExceededException"


def _custom(*extra: Any) -> Any:
    from insights_radar.modules.model import ModuleDefinition, ModuleTemplate, ToolGrant

    return ModuleDefinition(
        slug="watch",
        name="Watch",
        description="Watches things",
        template=ModuleTemplate.CUSTOM,
        output_kind=NodeType.INSIGHT,
        insight_kind="watch_item",
        insight_label="Watch items",
        instructions="Find watch items in the graph.",
        input_types=(NodeType.FACT,),
        grants=frozenset({ToolGrant.KG_READ, ToolGrant.KG_WRITE_OUTPUT, *extra}),
    )


# ---- graph ------------------------------------------------------------------------------------


def test_graph_create_reraises_unexpected_errors(cypher: Any, clock: FixedClock) -> None:
    # r3 B3-052: an output and its outbox entry are one query.
    repo = GraphRepository(Faulty(cypher, "CREATE (n:V:Node"), clock)
    with pytest.raises(ServiceUnavailableError):
        repo.create(Node(id="", type=NodeType.FACT, title="t", evidence_url=URL), "u")
    assert GraphRepository(cypher, clock).pending_changes() == []


def test_graph_upsert_reraises_unexpected_errors(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(Faulty(cypher, "CREATE (n:V:Node"), clock)
    with pytest.raises(ServiceUnavailableError):
        repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme"), "u")


def test_graph_update_reraises_unexpected_errors(cypher: Any, clock: FixedClock) -> None:
    node = GraphRepository(cypher, clock).create(Node(id="", type=NodeType.SIGNAL, title="s"), "u")
    repo = GraphRepository(Faulty(cypher, "SET n += $p"), clock)
    with pytest.raises(ServiceUnavailableError):
        repo.update(node.id, {"summary": "x"}, 1, "u")


def test_graph_link_reraises_unexpected_errors(cypher: Any, clock: FixedClock) -> None:
    good = GraphRepository(cypher, clock)
    a = good.create(Node(id="", type=NodeType.SIGNAL, title="s"), "u")
    b = good.create(Node(id="", type=NodeType.FACT, title="f", evidence_url=URL), "u")
    repo = GraphRepository(Faulty(cypher, "CREATE (a)-[r"), clock)
    with pytest.raises(ServiceUnavailableError):
        repo.link(a.id, EdgeType.SUPPORTS, b.id, "u")


def test_graph_upsert_fills_empty_description(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    a, _ = repo.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title="Acme"), "u")
    b, created = repo.upsert_entity(
        Node(id="", type=NodeType.ORGANIZATION, title="ACME", description="Motor maker"), "u"
    )
    assert not created and b.id == a.id and b.description == "Motor maker"


def test_graph_iterate_follows_pages(cypher: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> None:
    import insights_radar.graph.repository as repository

    good = GraphRepository(cypher, clock)
    for i in range(5):
        good.create(Node(id="", type=NodeType.SIGNAL, title=f"s{i}"), "u")
        clock.advance(timedelta(seconds=1))
    monkeypatch.setattr(repository, "MAX_PAGE", 2)
    assert len(list(good.iterate(NodeType.SIGNAL))) == 5
    assert len(list(good.iterate(NodeType.SIGNAL, cap=3))) == 3


# ---- modules ----------------------------------------------------------------------------------


def test_modules_record_create_errors_and_reraise_the_rest(ops_table: Any, clock: FixedClock) -> None:
    bad = ModuleRepository(Chaos(ops_table, {"put_item": THROTTLE, "update_item": THROTTLE}), clock)
    # A refused create no longer stops the Seed: each built-in is recorded with its error, so the migrations and
    # the import still run and the deploy judges every cause.
    report = bad.seed_builtins()
    assert report.failed and set(report.failed) == set(report.causes) and not report.created
    assert all(isinstance(e, ClientError) for e in report.causes.values())
    good = ModuleRepository(ops_table, clock)
    good.seed_builtins()
    custom = _custom()
    with pytest.raises(ClientError):
        bad.create(custom, "u")
    with pytest.raises(ClientError):
        bad.update("signal", {"enabled": True}, 1)
    with pytest.raises(ClientError):
        bad.claim_dispatch("signal", "2026-10-02T08:00:00.000Z", "2026-10-02T07:00:00.000Z")


def test_a_built_in_create_that_times_out_is_recorded(ops_table: Any, clock: FixedClock) -> None:
    """A network error on the create is recorded like a refusal, not raised."""
    from botocore.exceptions import ReadTimeoutError

    class TimesOut:
        def __init__(self, table: Any) -> None:
            self._t = table

        def put_item(self, **kw: Any) -> Any:
            raise ReadTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._t, name)

    report = ModuleRepository(TimesOut(ops_table), clock).seed_builtins()  # type: ignore[arg-type]
    assert report.failed and not report.created
    assert all(isinstance(e, ReadTimeoutError) for e in report.causes.values())


def test_a_throttled_custom_module_listing_is_a_warning(ops_table: Any, clock: FixedClock) -> None:
    """Code review seed-r10 #1: the Seed goes on to the bundle, the migrations and the import."""
    repo = ModuleRepository(Chaos(ops_table, {"query": THROTTLE}), clock)
    report = repo.seed_builtins()
    assert set(report.created) == {m.slug for m in builtin_modules()} and not report.failed
    assert THROTTLE in report.warnings["custom modules"]


def test_modules_conflicts(ops_table: Any, clock: FixedClock) -> None:
    repo = ModuleRepository(ops_table, clock)
    repo.seed_builtins()
    with pytest.raises(ConflictError):
        repo.update("signal", {"enabled": True}, 99)


def test_list_all_and_runs_follow_pages(ops_table: Any, clock: FixedClock) -> None:
    good = ModuleRepository(ops_table, clock)
    good.seed_builtins()
    paged = ModuleRepository(Chaos(ops_table, page=True), clock)
    assert len(paged.list_all()) == len(builtin_modules())
    for _ in range(3):
        good.put_run(
            ModuleRun("signal", good.new_run_id(), RunStatus.SUCCEEDED, "manual", "2026-10-02T08:00:00.000Z", "u")
        )
        clock.advance(timedelta(milliseconds=5))
    first, cursor = paged.list_runs("signal", 1)
    second, _ = paged.list_runs("signal", 1, cursor)
    assert len(first) == 1 and len(second) == 1 and first[0].run_id > second[0].run_id


def test_source_update_reraises_unexpected_errors(ops_table: Any, clock: FixedClock) -> None:
    from insights_radar.modules.model import SourceType

    good = ModuleRepository(ops_table, clock)
    good.seed_builtins()
    src = good.add_source("scout", "Forum", SourceType.RSS, "https://forum.example.com/rss")
    bad = ModuleRepository(Chaos(ops_table, {"update_item": THROTTLE}), clock)
    with pytest.raises(ClientError):
        bad.update_cursor("scout", src.id, "c")
    with pytest.raises(ClientError):
        bad.mark_source_read("scout", src.id)


def test_delete_custom_module_removes_its_sources(ops_table: Any, clock: FixedClock) -> None:
    from insights_radar.modules.model import SourceType, ToolGrant

    repo = ModuleRepository(ops_table, clock)
    repo.create(_custom(ToolGrant.SOURCES), "u")
    repo.add_source("watch", "Feed", SourceType.RSS, "https://feed.example.com/rss")
    repo.delete("watch")
    assert (
        ops_table.query(KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": "MODULE#watch"})["Items"]
        == []
    )


def test_source_cap(ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> None:
    from insights_radar.core.errors import ConflictError
    from insights_radar.modules import repository as mod_repo
    from insights_radar.modules.model import SourceType

    monkeypatch.setattr(mod_repo, "MAX_SOURCES", 1)
    repo = ModuleRepository(ops_table, clock)
    repo.seed_builtins()
    repo.add_source("scout", "A", SourceType.RSS, "https://a.example.com/rss")
    with pytest.raises(ConflictError, match="at most 1") as e:
        repo.add_source("scout", "B", SourceType.RSS, "https://b.example.com/rss")
    assert e.value.details == {"code": "too_many_sources"}


def test_stale_runs_do_not_hold_a_slot(ops_table: Any, clock: FixedClock) -> None:
    from insights_radar.core.clock import iso

    repo = ModuleRepository(ops_table, clock)
    repo.seed_builtins()
    repo.put_run(ModuleRun("signal", repo.new_run_id(), RunStatus.RUNNING, "manual", iso(clock.now()), "u"))
    assert repo.running_count("signal") == 1
    clock.advance(timedelta(hours=9))
    assert repo.running_count("signal", iso(clock.now() - timedelta(hours=8))) == 0


# ---- lost optimistic-lock races: the version matched on read, then changed before the write ----

RACE = "ConditionalCheckFailedException"


def test_lost_races_become_conflicts(cypher: Any, ops_table: Any, clock: FixedClock) -> None:
    import boto3

    from insights_radar.identity.principal import Principal, PrincipalKind, Role
    from insights_radar.product.model import ProductProfile
    from insights_radar.product.service import ProductService
    from insights_radar.radars.service import MemoryBlobStore, RadarService

    node = GraphRepository(cypher, clock).create(Node(id="", type=NodeType.SIGNAL, title="s"), "u")
    with pytest.raises(ConflictError):
        GraphRepository(_Bumped(cypher, node.id), clock).update(node.id, {"summary": "x"}, 1, "u")

    ModuleRepository(ops_table, clock).seed_builtins()
    racing = ModuleRepository(Chaos(ops_table, {"put_item": RACE}), clock)
    with pytest.raises(ConflictError):
        racing.update("signal", {"enabled": True}, 1)
    with pytest.raises(ConflictError):
        racing.create(_custom(), "u")

    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="race")
    p = ProductService(ops_table, s3, "race", None, clock).create(ProductProfile("", "DeskPro", "Desk"), "u")
    with pytest.raises(ConflictError):
        ProductService(Chaos(ops_table, {"put_item": RACE}), s3, "race", None, clock).update(p.id, {"summary": "x"}, 1)

    owner = Principal(PrincipalKind.USER, "own", Role.EDITOR, "owner@example.com")
    store = MemoryBlobStore()
    RadarService(ops_table, store, clock).create(owner, "r", "R", template="blank")
    with pytest.raises(ConflictError):
        RadarService(Chaos(ops_table, {"put_item": RACE}), store, clock).update_meta(owner, "r", {"name": "R2"}, 1)


def test_runs_budgets_and_audit_expire(ops_table: Any, clock: FixedClock) -> None:
    from insights_radar.audit.log import AuditLog
    from insights_radar.core.clock import iso
    from insights_radar.core.tokens import TokenUsage
    from insights_radar.identity.principal import Principal, PrincipalKind, Role

    repo = ModuleRepository(ops_table, clock)
    run = ModuleRun("signal", repo.new_run_id(), RunStatus.SUCCEEDED, "manual", iso(clock.now()), "u")
    repo.put_run(run)
    repo.charge("signal", TokenUsage(10, 1, 0, 0))
    AuditLog(ops_table, clock).record(Principal(PrincipalKind.USER, "s", Role.ADMIN, "a@example.com"), "x", "y")
    now = int(clock.now().timestamp())
    items = ops_table.scan()["Items"]
    ttls = {i["pk"].split("#")[0]: int(i["ttl"]) - now for i in items if "ttl" in i}
    assert ttls == {"MODULE": 180 * 86400, "BUDGET": 90 * 86400, "AUDIT": 400 * 86400}
    assert not any("expires_at" in i for i in items)


def test_an_audit_row_is_never_written_over_an_existing_one(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r14 #4: with a PutItem-only grant, the put itself must not replace a row."""
    from botocore.exceptions import ClientError

    from insights_radar.audit.log import AuditLog

    class SameIds:
        def uuid7(self) -> str:
            return "0190-fixed"

    log = AuditLog(ops_table, clock)
    log._ids = SameIds()  # type: ignore[assignment]
    log.record_actor("module:signal", "", "agent.kg_save_output", "n1")
    # Another event's row at the key: not replaced, and the lost row is not silent (code review r54 #4).
    with pytest.raises(ClientError):
        log.record_actor("module:signal", "", "agent.kg_save_output", "n2")
    (row,) = [i for i in ops_table.scan()["Items"] if i["pk"].startswith("AUDIT#")]
    assert row["target"] == "n1"


def test_an_audit_put_retried_after_a_lost_reply_is_not_an_error(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r53 #1: the retry's condition fails on the row the first attempt wrote."""
    from botocore.exceptions import ClientError

    from insights_radar.audit.log import AuditLog

    class Retried:
        def __init__(self, table: Any) -> None:
            self._t = table

        def put_item(self, **kwargs: Any) -> None:
            self._t.put_item(**kwargs)
            self._t.put_item(**kwargs)  # the SDK's retry: its condition fails on the row just written

    AuditLog(Retried(ops_table), clock).record_actor("system:test", "", "x.done", "t")
    rows = ops_table.scan()["Items"]
    assert [r["action"] for r in rows if r.get("kind") == "audit"] == ["x.done"]

    class Throttled(Retried):
        def put_item(self, **kwargs: Any) -> None:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "PutItem")

    with pytest.raises(ClientError):
        AuditLog(Throttled(ops_table), clock).record_actor("system:test", "", "x.done", "t")


def test_graph_unlink_of_a_vanished_end_and_a_busy_graph(cypher: Any, clock: FixedClock) -> None:
    good = GraphRepository(cypher, clock)
    a = good.create(Node(id="", type=NodeType.SIGNAL, title="s"), "u")
    b = good.create(Node(id="", type=NodeType.FACT, title="f", evidence_url=URL), "u")
    good.link(a.id, EdgeType.SUPPORTS, b.id, "u")
    drop_node(cypher, b.id)  # the edge went with it: degrees are counted, so nothing drifts
    assert not good.unlink(a.id, EdgeType.SUPPORTS, b.id)
    assert good.get(a.id).out_degree == 0
    c = good.create(Node(id="", type=NodeType.FACT, title="g", evidence_url=URL), "u")
    good.link(a.id, EdgeType.SUPPORTS, c.id, "u")
    with pytest.raises(ServiceUnavailableError):
        GraphRepository(Faulty(cypher, "DELETE r"), clock).unlink(a.id, EdgeType.SUPPORTS, c.id)
    assert good.get(a.id).out_degree == 1


class _Bumped:
    """Writes another version of the node just before the update's own write: a lost race."""

    def __init__(self, inner: Any, node_id: str) -> None:
        self.inner, self.node_id = inner, node_id

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "WHERE n.version = $v" in query:
            self.inner.run("MATCH (n:V:Node {`~id`: $id}) SET n.version = n.version + 1", {"id": self.node_id})
        result: list[dict[str, Any]] = self.inner.run(query, params)
        return result
