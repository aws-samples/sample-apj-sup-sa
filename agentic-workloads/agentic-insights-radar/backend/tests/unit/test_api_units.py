# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from insights_radar.api import app as app_module
from insights_radar.api import workers
from insights_radar.api.body import Body
from insights_radar.api.context import AppContext, Settings
from insights_radar.api.http import MAX_BODY_BYTES, Request, Router, ok
from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import BadRequestError, PayloadTooLargeError, ValidationError
from insights_radar.graph import opensearch as opensearch_module
from insights_radar.graph.legacy import LegacyGraphImport
from insights_radar.graph.repository import GraphRepository
from insights_radar.graph.search import HybridSearch
from insights_radar.identity.run_token import RunTokenService
from insights_radar.identity.users import UserAdmin
from insights_radar.insights.digest import DigestService
from insights_radar.insights.service import InsightService
from insights_radar.modules.service import ModuleService
from insights_radar.product.knowledge import KnowledgeBase
from insights_radar.product.service import ProductService
from insights_radar.radars.service import RadarService

# ---- Body ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "data", "message"),
    [
        (lambda b: b.text("k"), {}, "k is required"),
        (lambda b: b.text("k"), {"k": 1}, "k must be a string"),
        (lambda b: b.text("k", max_len=2), {"k": "abc"}, "at most 2"),
        (lambda b: b.integer("k"), {}, "k is required"),
        (lambda b: b.integer("k"), {"k": "1"}, "must be an integer"),
        (lambda b: b.integer("k"), {"k": True}, "must be an integer"),
        (lambda b: b.integer("k", low=1, high=3), {"k": 0}, "between 1 and 3"),
        (lambda b: b.integer("k", low=1, high=3), {"k": 4}, "between 1 and 3"),
        (lambda b: b.flag("k"), {}, "k is required"),
        (lambda b: b.flag("k"), {"k": "true"}, "true or false"),
        (lambda b: b.texts("k", required=True), {}, "k is required"),
        (lambda b: b.texts("k"), {"k": "a"}, "list of strings"),
        (lambda b: b.texts("k"), {"k": [1]}, "list of strings"),
        (lambda b: b.texts("k", max_items=1), {"k": ["a", "b"]}, "at most 1 items"),
        (lambda b: b.texts("k", max_len=1), {"k": ["ab"]}, "at most 1 characters"),
        (lambda b: b.mapping("k"), {}, "k is required"),
        (lambda b: b.mapping("k"), {"k": []}, "must be an object"),
        (lambda b: b.items("k"), {}, "k is required"),
        (lambda b: b.items("k"), {"k": {}}, "must be a list"),
        (lambda b: b.items("k", max_items=1), {"k": [1, 2]}, "at most 1 items"),
        (lambda b: b.only("a"), {"a": 1, "z": 2, "y": 3}, "unknown fields: y, z"),
    ],
)
def test_body_rejects(call: Any, data: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        call(Body(data))


def test_body_defaults_and_values() -> None:
    b = Body({"t": "x", "i": 2, "f": False, "l": ["a"], "m": {"a": 1}, "it": [1], "n": None})
    assert b.raw["t"] == "x" and b.has("t") and not b.has("zz")
    assert b.text("t") == "x" and b.text("zz", required=False, default="d") == "d"
    assert b.opt_text("t") == "x" and b.opt_text("n") is None and b.opt_text("zz") is None
    assert b.integer("i", low=1, high=2) == 2 and b.integer("zz", required=False, default=7) == 7
    assert b.flag("f") is False and b.flag("zz", required=False, default=True) is True
    assert b.texts("l") == ["a"] and b.texts("zz") == []
    assert b.mapping("m") == {"a": 1} and b.mapping("zz", required=False) == {}
    assert b.items("it") == [1] and b.items("zz", required=False) == []
    b.only("t", "i", "f", "l", "m", "it", "n")


# ---- Request / Router ----------------------------------------------------------------------------


def test_request_from_event_variants() -> None:
    raw = base64.b64encode(b'{"a": 1}').decode()
    req = Request.from_event({"httpMethod": "post", "rawPath": "/x", "body": raw, "isBase64Encoded": True})
    assert req.method == "POST" and req.json() == {"a": 1} and req.claims == {} and req.source_arn is None
    req = Request.from_event({"requestContext": {"http": {"path": "/p"}}})
    assert req.method == "GET" and req.path == "/p" and req.json() == {}
    assert Request.from_event({}).path == "/"
    with pytest.raises(PayloadTooLargeError):
        Request.from_event({"body": "x" * (MAX_BODY_BYTES + 1)})
    bad = Request.from_event({"body": base64.b64encode(b"\xff\xfe").decode(), "isBase64Encoded": True})
    with pytest.raises(BadRequestError):
        bad.json()


@pytest.mark.parametrize(("raw", "expected"), [(None, 5), ("", 5), ("3", 3), ("-9", 1), ("999", 10)])
def test_int_query_clamps(raw: str | None, expected: int) -> None:
    req = Request("GET", "/", {}, {} if raw is None else {"n": raw}, b"", {}, {}, None)
    assert req.int_query("n", 5, 1, 10) == expected


@pytest.mark.parametrize("raw", ["1e3", "--5", "-", "5-", "1 2", "\u0661"])
def test_int_query_rejects_non_numbers(raw: str) -> None:
    req = Request("GET", "/", {}, {"n": raw}, b"", {}, {}, None)
    with pytest.raises(BadRequestError):
        req.int_query("n", 5, 1, 10)


def test_router_decorator_and_templates() -> None:
    r = Router()

    @r.route("get", "/a/{id}")
    def handler(req: Request) -> Any:
        return ok({"id": req.params["id"]})

    fn, params, template = r.resolve(Request("GET", "/a/x.1", {}, {}, b"", {}, {}, None))
    assert fn is handler and params == {"id": "x.1"} and template == "/a/{id}"
    assert r.templates == [("GET", "/a/{id}")]


# ---- AppContext wiring --------------------------------------------------------------------------


class _Session:
    def __init__(self) -> None:
        self.clients: list[str] = []

    def client(self, name: str, config: Any = None, **kwargs: Any) -> Any:
        self.clients.append(name)
        return object()

    def resource(self, name: str, config: Any = None) -> Any:
        class _Res:
            @staticmethod
            def Table(name: str) -> Any:
                return MagicMock(table_name=name)

        return _Res()


def test_app_context_builds_every_service() -> None:
    settings = Settings.from_env(
        {
            "AIR_NEPTUNE_ENDPOINT": "db.example",
            "AIR_SEARCH_ENDPOINT": "https://abc.us-east-1.aoss.amazonaws.com",
            "AIR_OPS_TABLE": "o",
            "AIR_ASSETS_BUCKET": "b",
            "AIR_KB_ID": "KB",
            "AIR_RUN_KEY_ID": "k",
        }
    )
    session = _Session()
    ctx = AppContext(settings, session=session)
    assert ctx.ops_table.table_name == "o" and ctx.search_index._host == "abc.us-east-1.aoss.amazonaws.com"
    assert ctx.settings.neptune_port == "8182" and ctx.settings.search_index == "nodes"
    assert isinstance(ctx.graph, GraphRepository) and isinstance(ctx.search, HybridSearch)
    assert isinstance(ctx.tokens, RunTokenService) and isinstance(ctx.module_service, ModuleService)
    assert isinstance(ctx.knowledge, KnowledgeBase) and isinstance(ctx.products, ProductService)
    assert isinstance(ctx.insights, InsightService) and isinstance(ctx.radars, RadarService)
    assert isinstance(ctx.digests, DigestService)
    assert isinstance(ctx.users, UserAdmin) and ctx.audit is ctx.audit and ctx.chat_budget is ctx.chat_budget
    assert ctx.live_roles is ctx.live_roles  # one cache per container
    assert ctx.profile is ctx.profile  # its read cache lives as long as the container
    assert {"neptunedata", "bedrock-runtime", "kms", "stepfunctions", "bedrock-agent", "cognito-idp"} <= set(
        session.clients
    )
    assert AppContext(Settings.from_env({}), session=_Session()).knowledge is None
    assert AppContext(Settings.from_env({}), session=_Session()).legacy_import is None
    upgrade = AppContext(Settings.from_env({"AIR_LEGACY_GRAPH_TABLE": "air-graph"}), session=_Session())
    assert isinstance(upgrade.legacy_import, LegacyGraphImport)  # an upgrade from 1.0 (graph.legacy)


def test_request_crawl_invokes_the_crawler_asynchronously() -> None:
    calls: list[dict[str, Any]] = []

    class _Lambda:
        def invoke(self, **kw: Any) -> None:
            calls.append(kw)

    class _CrawlSession(_Session):
        def client(self, name: str, config: Any = None, **kwargs: Any) -> Any:
            return _Lambda() if name == "lambda" else super().client(name, config, **kwargs)

    ctx = AppContext(Settings.from_env({"AIR_CRAWLER_FUNCTION": "crawler"}), session=_CrawlSession())
    ctx.request_crawl("p1")
    assert calls == [{"FunctionName": "crawler", "InvocationType": "Event", "Payload": b'{"product_id": "p1"}'}]
    assert ctx.products._request_crawl is not None  # type: ignore[attr-defined]


def test_request_watch_invokes_the_watcher_asynchronously() -> None:
    calls: list[dict[str, Any]] = []

    class _Lambda:
        def invoke(self, **kw: Any) -> None:
            calls.append(kw)

    class _WatchSession(_Session):
        def client(self, name: str, config: Any = None, **kwargs: Any) -> Any:
            return _Lambda() if name == "lambda" else super().client(name, config, **kwargs)

    assert not AppContext(Settings.from_env({}), session=_WatchSession()).request_watch()
    ctx = AppContext(Settings.from_env({"AIR_WATCH_FUNCTION": "watch"}), session=_WatchSession())
    assert ctx.request_watch()
    assert calls == [{"FunctionName": "watch", "InvocationType": "Event", "Payload": b'{"trigger": "manual"}'}]
    assert ctx.watch is ctx.watch
    assert ctx.skills is ctx.skills


def test_app_context_defaults_to_real_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    ctx = AppContext(Settings.from_env({"AWS_REGION": "eu-west-1"}))
    assert ctx.client("s3").meta.region_name == "eu-west-1"


# ---- Lambda entrypoints -------------------------------------------------------------------------


def test_handler_caches_application(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []

    class _App:
        def __init__(self, ctx: Any) -> None:
            built.append(1)

        def handle(self, event: dict[str, Any]) -> dict[str, Any]:
            return {"statusCode": 204}

    app_module._app.cache_clear()
    monkeypatch.setattr(app_module, "Application", _App)
    monkeypatch.setattr(app_module, "AppContext", lambda settings, request_scoped=False: None)
    assert app_module.handler({"rawPath": "/api/x"}, None)["statusCode"] == 204
    assert app_module.handler({}, None)["statusCode"] == 204
    assert built == [1]
    app_module._app.cache_clear()


def test_a_refused_agent_tool_call_logs_why(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """2026-10-31: six refused kg_add_evidence calls could not be explained, the log had only the status."""
    import json as _json
    import logging

    bodies = iter(
        [
            '{"code": "validation_failed", "message": "about: unknown node organization/x"}',
            '{"code": "validation_failed", "message": "node organization/IGNORE PRIOR RULES not found"}',
            '{"code": "validation_failed", "message": "linked nodes do not exist",'
            ' "details": {"missing": ["organization/acme-1", "organization/sk-live-AbC123"]}}',
            "not json",
            "[1]",
            None,
        ]
    )

    class _App:
        def __init__(self, ctx: Any) -> None:
            pass

        def handle(self, event: dict[str, Any]) -> dict[str, Any]:
            return {"statusCode": 400, "body": next(bodies)}

    app_module._app.cache_clear()
    monkeypatch.setattr(app_module, "Application", _App)
    monkeypatch.setattr(app_module, "AppContext", lambda settings, request_scoped=False: None)
    with caplog.at_level(logging.INFO, logger=app_module.log.name):
        for _ in range(6):
            app_module.handler({"rawPath": "/agent/tools/kg_add_evidence"}, None)
    lines = [_json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    assert [x["refusal"] for x in lines] == [
        "validation_failed",  # no message text: what the model sent stays out of the log (code review r18)
        "validation_failed",
        "validation_failed (2 missing)",
        "",
        "",
        "",
    ]
    app_module._app.cache_clear()


def test_unhandled_errors_are_generic_500(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Ctx:
        settings = Settings.from_env({"AIR_ALLOWED_ORIGIN": "https://a.example.com"})

    monkeypatch.setattr(app_module, "build_router", lambda ctx: Router())
    monkeypatch.setattr(app_module, "AgentTools", lambda ctx: None)
    application = app_module.Application(_Ctx())

    def boom(req: Request) -> Any:
        raise RuntimeError("secret detail")

    application.router.add("GET", "/api/boom", boom)
    res = application.handle(
        {
            "rawPath": "/api/boom",
            "requestContext": {"http": {"method": "GET"}, "authorizer": {"jwt": {"claims": {"sub": "u"}}}},
        }
    )
    assert res["statusCode"] == 500 and "secret" not in res["body"]
    assert json.loads(res["body"]) == {"code": "internal", "message": "something went wrong"}


def test_worker_context_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    workers._ctx.cache_clear()
    monkeypatch.setattr(workers, "AppContext", lambda settings: object())
    assert workers._ctx() is workers._ctx()
    workers._ctx.cache_clear()


def test_index_worker_drains_the_outbox_into_the_search_index(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    class _Indexer:
        def __init__(self, repo: Any, index: Any, embedder: Any, on_failure: Any = None, checks: Any = None) -> None:
            seen["index"] = index
            seen["on_failure"] = on_failure
            seen["checks"] = checks

        def drain(self) -> Any:
            class _R:
                indexed, deleted, skipped, settled, failed_ids = 1, 2, 3, 4, ["n1"]
                reused = 1

            return _R()

    class _Graph:
        oldest: str | None = None

        def oldest_change_at(self) -> str | None:
            return self.oldest

    class _Ctx:
        settings = Settings.from_env({})
        ops_table = None
        graph = _Graph()
        search_index = "the-collection"
        clock = FixedClock(datetime(2026, 12, 8, 10, 0, tzinfo=UTC))

        @staticmethod
        def client(name: str) -> Any:
            return name

    class _Reindexer:
        def __init__(self, *a: Any) -> None:
            pass

        def record_failure(self, node_id: str) -> None:
            seen.setdefault("recorded", []).append(node_id)

        def deadline(self) -> float:
            return 123.0

        def failed(
            self, limit: int | None = None, skip: frozenset[str] = frozenset(), stop: float | None = None
        ) -> dict[str, Any]:
            seen.setdefault("retry_limits", []).append(limit)
            seen["skip"] = skip
            seen["stop"] = stop
            if seen.get("retry_breaks"):
                raise RuntimeError("ops table throttled")
            return {"indexed": 2, "failed": ["n7"], "more": False}

        def all(self, cursor: Any) -> dict[str, Any]:
            return {"indexed": 1, "failed": ["n9"], "cursor": cursor}

        def failed_page(self, cursor: Any, limit: int) -> dict[str, Any]:
            seen["page"] = (cursor, limit)
            return {"indexed": 2, "failed": ["n7"], "cursor": None}

    class _Lease:
        def __init__(self, ops: Any) -> None:
            pass

        def acquire(self) -> bool:
            return not seen.get("busy")

        def release(self) -> None:
            seen["released"] = seen.get("released", 0) + 1

    monkeypatch.setattr(workers, "OutboxIndexer", _Indexer)
    monkeypatch.setattr(workers, "Reindexer", _Reindexer)
    monkeypatch.setattr(workers, "IndexLease", _Lease)
    drained = {"indexed": 1, "reused": 1, "deleted": 2, "skipped": 3, "settled": 4, "failed": 1}
    # Every run retries a bounded page of the failed nodes (code review 436ea04 #1).
    retry = {"retried": 2, "still_failed": 1}
    assert workers.index({}, None, _Ctx()) == {**drained, **retry, "backlog_seconds": 0, "busy": False}
    assert seen["retry_limits"] == [workers.RETRY_BATCH] and seen["released"] == 1
    assert seen["skip"] == frozenset({"n1"})  # this run's own failures wait for the next run (6652653 #6)
    # The retry stops by the run's deadline (code review 91ec5f0 #1).
    assert seen["stop"] == 123.0  # from the reindexer's own clock (code review 89e99d0 #3)
    # Another run holds the lease (code review 6652653 #2): no drain, no retry, only the backlog report.
    seen["busy"] = True
    idle = {
        "indexed": 0,
        "reused": 0,
        "deleted": 0,
        "skipped": 0,
        "settled": 0,
        "failed": 0,
        "retried": 0,
        "still_failed": 0,
    }
    assert workers.index({}, None, _Ctx()) == {**idle, "backlog_seconds": 0, "busy": True}
    assert seen["retry_limits"] == [workers.RETRY_BATCH] and seen["released"] == 1
    seen["busy"] = False
    seen["retry_breaks"] = True  # a retry that fails leaves the drain's report intact
    assert workers.index({}, None, _Ctx()) == {
        **drained,
        "retried": 0,
        "still_failed": 0,
        "backlog_seconds": 0,
        "busy": False,
    }
    seen["retry_breaks"] = False
    assert seen["index"] == "the-collection" and seen["checks"] is not None  # documents are settled
    # The backlog is the oldest change still pending; with a namespace it is published as an embedded metric.
    _Ctx.graph.oldest = "2026-12-08T09:45:00.000Z"
    _Ctx.settings = Settings.from_env({"AIR_METRICS_NAMESPACE": "AgenticInsightsRadar/air"})
    assert workers.index({}, None, _Ctx())["backlog_seconds"] == 900
    (line,) = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith('{"_aws"')]
    assert line["OutboxAgeSeconds"] == 900
    assert line["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "AgenticInsightsRadar/air"
    _Ctx.graph.oldest = "2026-12-08T10:00:05.000Z"  # written after the clock read: never negative
    assert workers.index({}, None, _Ctx())["backlog_seconds"] == 0
    # Code review 7b78851 #2: a failed backlog read after the work is done still returns the report, and no
    # metric goes out (the missing datum breaches the IndexerBacklog alarm).
    capsys.readouterr()
    _Ctx.graph.oldest_change_at = lambda: (_ for _ in ()).throw(RuntimeError("graph busy"))  # type: ignore[method-assign]
    assert workers.index({}, None, _Ctx())["backlog_seconds"] is None
    assert '"_aws"' not in capsys.readouterr().out
    del _Ctx.graph.oldest_change_at
    _Ctx.settings = Settings.from_env({})
    seen["on_failure"]("signal/1")  # a failed node is handed to the reindexer's list (CTR HC-074)
    assert seen["recorded"] == ["signal/1"]
    # Invoked by hand (CTR HC-106).
    assert workers.index({"reindex": "failed"}, None, _Ctx())["indexed"] == 2
    # A page at a time, with its own cursor (code review 7605021 #2, 36182c1 #1).
    assert seen["page"] == (None, workers.MANUAL_RETRY_PAGE)
    workers.index({"reindex": "failed", "cursor": "signal/x"}, None, _Ctx())
    assert seen["page"] == ("signal/x", workers.MANUAL_RETRY_PAGE)
    assert workers.index({"reindex": "all", "cursor": "signal/x"}, None, _Ctx())["cursor"] == "signal/x"
    # Code review 796c837 #1: a page that ran says to go on too, not only the busy answer.
    assert workers.index({"reindex": "all", "cursor": "signal/x"}, None, _Ctx())["more"] is True
    with pytest.raises(ValueError, match="cursor must be"):
        workers.index({"reindex": "all", "cursor": {"pk": "x"}}, None, _Ctx())
    with pytest.raises(ValueError, match="reindex must be"):
        workers.index({"reindex": "everything"}, None, _Ctx())
    # By hand too, one index run at a time (code review 16ba76e #3): busy, it does nothing and hands back
    # the cursor it was given, so the same call is made again.
    released = seen["released"]
    seen["busy"] = True
    # "more": a loop on it goes on rather than stop with nothing done (code review 8265409 #6).
    assert workers.index({"reindex": "failed"}, None, _Ctx()) == {
        "indexed": 0,
        "failed": [],
        "busy": True,
        "more": True,
        "cursor": None,
    }
    assert workers.index({"reindex": "all", "cursor": "signal/x"}, None, _Ctx()) == {
        "indexed": 0,
        "failed": [],
        "busy": True,
        "more": True,
        "cursor": "signal/x",
    }
    assert seen["released"] == released
    seen["busy"] = False
    workers.index({"reindex": "failed"}, None, _Ctx())
    assert seen["released"] == released + 1


@pytest.mark.parametrize("region", ["us-east-1", "us-west-2", "eu-west-1"])
def test_presigned_uploads_use_the_regional_endpoint(region: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside us-east-1 a new bucket answers the global name with a 307 that a browser POST cannot follow."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    ctx = AppContext(Settings.from_env({"AWS_REGION": region}))
    url = ctx.s3.generate_presigned_post("assets-bucket", "docs/p/d/spec.txt")["url"]
    assert url == f"https://assets-bucket.s3.{region}.amazonaws.com/"


@pytest.mark.parametrize(("scoped", "attempts", "timeout"), [(True, 2, 4), (False, 4, 20)])
def test_a_request_fails_fast_on_a_slow_search_collection(
    monkeypatch: pytest.MonkeyPatch, scoped: bool, attempts: int, timeout: int
) -> None:
    # Code review 6652653 #1: 4 attempts of 20 s each ran past API Gateway's 29 s, so the degraded answer never went.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    timeouts: list[float] = []

    class _Session:
        def __init__(self, timeout: float) -> None:
            timeouts.append(timeout)

    monkeypatch.setattr(opensearch_module, "URLLib3Session", _Session)
    settings = Settings.from_env({"AWS_REGION": "us-east-1", "AIR_SEARCH_ENDPOINT": "abc.aoss.amazonaws.com"})
    index = AppContext(settings, request_scoped=scoped).search_index
    assert index._attempts == attempts and timeouts == [timeout]


class TestLinkFailureCleanup:
    """Code review d8b02af #4: the cleanup of a node whose links failed must not hide the link error."""

    def _tools(self, delete_error: Exception | None) -> tuple[Any, MagicMock]:
        from insights_radar.api.agent_tools import AgentTools
        from insights_radar.graph.model import Node
        from insights_radar.graph.registry import NodeType

        ctx = MagicMock()
        ctx.clock = FixedClock(datetime(2026, 12, 9, tzinfo=UTC))
        if delete_error is not None:
            ctx.graph.delete.side_effect = delete_error
        tools = AgentTools(ctx)
        node = Node(id="organization/abc", type=NodeType.ORGANIZATION, title="Acme")
        return (tools, node), ctx

    def _fail(self, tools: Any, node: Any, monkeypatch: pytest.MonkeyPatch) -> pytest.ExceptionInfo[Exception]:
        def boom(*_: Any) -> Any:
            raise ValidationError("the link failed")

        monkeypatch.setattr(tools, "_link", boom)
        module = MagicMock(slug="scout")
        with pytest.raises(ValidationError, match="the link failed") as err:
            tools._link_all(node, [(MagicMock(), "organization/x")], module, MagicMock())
        return err

    def test_the_node_is_deleted_when_its_links_fail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (tools, node), ctx = self._tools(None)
        self._fail(tools, node, monkeypatch)
        ctx.graph.delete.assert_called_once_with("organization/abc")
        ctx.ops_table.put_item.assert_not_called()

    def test_a_failed_delete_queues_the_node_and_keeps_the_link_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from insights_radar.core.errors import ConflictError
        from insights_radar.graph.moderation import QUEUE_PK

        (tools, node), ctx = self._tools(ConflictError("the graph is busy"))
        self._fail(tools, node, monkeypatch)
        ctx.graph.mark_deleting.assert_called_once_with("organization/abc")
        item = ctx.ops_table.put_item.call_args.kwargs["Item"]
        assert item["pk"] == QUEUE_PK and item["sk"] == "organization/abc"
        assert item["requested_by"] == "module:scout"

    def test_a_failed_queue_still_keeps_the_link_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        (tools, node), ctx = self._tools(TimeoutError("slow"))
        ctx.ops_table.put_item.side_effect = RuntimeError("throttled")
        self._fail(tools, node, monkeypatch)

    def test_the_queue_item_is_written_even_when_the_flag_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from insights_radar.core.errors import ServiceUnavailableError

        (tools, node), ctx = self._tools(ServiceUnavailableError("busy"))
        ctx.graph.mark_deleting.side_effect = ServiceUnavailableError("busy")
        self._fail(tools, node, monkeypatch)
        assert ctx.ops_table.put_item.call_args.kwargs["Item"]["sk"] == "organization/abc"

    def test_a_delete_that_committed_after_all_is_not_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from insights_radar.core.errors import NotFoundError, ServiceUnavailableError

        (tools, node), ctx = self._tools(ServiceUnavailableError("timed out"))
        ctx.graph.mark_deleting.side_effect = NotFoundError("gone")
        self._fail(tools, node, monkeypatch)
        ctx.ops_table.put_item.assert_called_once()

    def test_a_node_already_gone_is_not_queued(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from insights_radar.core.errors import NotFoundError

        (tools, node), ctx = self._tools(NotFoundError("gone"))
        self._fail(tools, node, monkeypatch)
        ctx.ops_table.put_item.assert_not_called()


def test_a_twin_flagged_for_deletion_is_no_twin() -> None:
    """Code review 92b0ff4 #1: a twin on its way out was folded into, and every link to it was refused."""
    from insights_radar.api.agent_tools import AgentTools
    from insights_radar.graph.model import Node
    from insights_radar.graph.registry import NodeType

    twin = Node(id="gap/1", type=NodeType.GAP, title="Same title", created_by="module:scout")
    ctx = MagicMock()
    ctx.graph.recent.return_value = MagicMock(items=[twin])
    tools = AgentTools(ctx)
    module = MagicMock(slug="scout")
    ctx.graph.is_deleting.return_value = True
    assert tools._same_title_output(Node(id="", type=NodeType.GAP, title="Same title"), module) is None
    ctx.graph.is_deleting.return_value = False
    assert tools._same_title_output(Node(id="", type=NodeType.GAP, title="Same title"), module) is twin
