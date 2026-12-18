# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Branch cases: the 'nothing to do' side of conditionals."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import boto3
import pytest
from botocore.exceptions import ReadTimeoutError

from insights_radar.api import workers
from insights_radar.api.app import Application
from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import ConflictError, RateLimitedError
from insights_radar.core.html import HtmlSanitizer
from insights_radar.graph.model import Node
from insights_radar.graph.registry import EdgeType, NodeType
from insights_radar.graph.repository import GraphRepository
from insights_radar.identity.principal import Principal, PrincipalKind, Role
from insights_radar.identity.users import UserAdmin
from insights_radar.product.model import IngestionStatus, ProductProfile
from insights_radar.radars.service import MemoryBlobStore, RadarService
from tests.integration.harness import Client, TestContext, ensure_running
from tests.unit.test_failure_paths import THROTTLE, Chaos


class _PagedCognito:
    """moto paginates ``list_users_in_group``; force one user per page so the loop runs."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._real, name)
        if name == "list_users_in_group":
            return lambda **kw: attr(**{**kw, "Limit": 1})
        return attr


def test_group_listings_follow_pages(aws: Any) -> None:
    c = boto3.client("cognito-idp", region_name="us-east-1")
    pool = c.create_user_pool(PoolName="p")["UserPool"]["Id"]
    for g in ("admin", "editor"):
        c.create_group(UserPoolId=pool, GroupName=g)
    users = UserAdmin(_PagedCognito(c), pool)
    a = users.invite("a@example.com", Role.ADMIN)
    b = users.invite("b@example.com", Role.ADMIN)
    e = users.invite("e@example.com", Role.EDITOR)
    assert {u.role for u in users.list_page()[0]} == {Role.ADMIN, Role.EDITOR}
    assert users.set_role(e.username, Role.EDITOR).role is Role.EDITOR  # same role: nothing removed
    assert users.set_role(a.username, Role.VIEWER).role is Role.VIEWER
    with pytest.raises(ConflictError):
        users.set_enabled(b.username, False)  # b is now the only admin


class _NoEmailsLeft:
    """Cognito with its daily invitation email quota used up (or, given a message, another limit)."""

    def __init__(self, real: Any, message: str = "Exceeded daily email limit") -> None:
        self._real = real
        self._message = message

    def __getattr__(self, name: str) -> Any:
        if name == "admin_create_user":

            def refuse(**kw: Any) -> Any:
                raise self._real.exceptions.LimitExceededException(
                    {"Error": {"Code": "LimitExceededException", "Message": self._message}},
                    "AdminCreateUser",
                )

            return refuse
        return getattr(self._real, name)


def test_an_invite_past_the_daily_email_limit_is_a_429(aws: Any) -> None:
    # e2e 796c837: the quota came back as a bare 500.
    c = boto3.client("cognito-idp", region_name="us-east-1")
    pool = c.create_user_pool(PoolName="p")["UserPool"]["Id"]
    with pytest.raises(RateLimitedError, match="daily allowance") as err:
        UserAdmin(_NoEmailsLeft(c), pool).invite("late@example.com", Role.VIEWER)
    assert err.value.status == 429 and err.value.details["code"] == "email_limit"
    # Code review a30a66e #1, 9129496 #4: an hour's wait, not a minute, and not a guessed reset time.
    from insights_radar.api.http import error_response

    assert error_response(err.value).headers["Retry-After"] == "3600"


def test_an_other_limit_that_names_the_email_attribute_is_not_the_email_quota(aws: Any) -> None:
    # Code review 9129496 #5: "email" anywhere in the exception text was taken for the daily quota.
    c = boto3.client("cognito-idp", region_name="us-east-1")
    pool = c.create_user_pool(PoolName="p")["UserPool"]["Id"]
    with pytest.raises(RateLimitedError, match="one of its limits"):
        UserAdmin(_NoEmailsLeft(c, "Too many updates to the email attribute"), pool).invite(
            "y@example.com", Role.VIEWER
        )


def test_an_invite_past_another_cognito_limit_is_not_called_the_email_quota(aws: Any) -> None:
    # Code review a30a66e #4: "try again tomorrow, or set up SES" fixed nothing for any other limit.
    c = boto3.client("cognito-idp", region_name="us-east-1")
    pool = c.create_user_pool(PoolName="p")["UserPool"]["Id"]
    with pytest.raises(RateLimitedError, match="one of its limits") as err:
        UserAdmin(_NoEmailsLeft(c, "Too many requests for this resource"), pool).invite("x@example.com", Role.VIEWER)
    assert err.value.details == {"code": "user_pool_limit"}


def test_sanitizer_ignores_self_closing_non_br() -> None:
    assert HtmlSanitizer.sanitize("a<img src=x />b<br/>c") == "ab<br>c"


def test_graph_branch_cases(cypher: Any, clock: FixedClock) -> None:
    repo = GraphRepository(cypher, clock)
    a, _ = repo.upsert_entity(Node(id="", type=NodeType.TOPIC, title="Desks", attributes={"k": "v"}), "u")
    same, created = repo.upsert_entity(Node(id="", type=NodeType.TOPIC, title="desks", attributes={"k": "w"}), "u")
    assert not created and same.attributes == {"k": "v"} and same.version == 1
    b, _ = repo.upsert_entity(Node(id="", type=NodeType.TOPIC, title="Chairs"), "u")
    repo.link(a.id, EdgeType.RELATED_TO, b.id, "u")
    assert repo.delete(a.id) == 1 and repo.get(b.id).in_degree == 0
    for i in range(3):
        repo.create(Node(id="", type=NodeType.SIGNAL, title=f"s{i}"), "u")
    assert len(list(repo.iterate(NodeType.SIGNAL, cap=2))) == 2


@pytest.fixture
def ctx(cypher: Any, ops_table: Any, clock: FixedClock) -> TestContext:
    return TestContext(cypher, ops_table, clock)


def test_sweep_without_knowledge_base_or_finished_ingestion(ctx: TestContext) -> None:
    ctx.products.create(ProductProfile("", "DeskPro", "Desk"), "u")
    ctx.knowledge.source_status = lambda source_id=None: (IngestionStatus.INDEXING, None)  # type: ignore[method-assign]
    assert workers.sweep({}, None, ctx)["documents_marked"] == 0
    ctx.knowledge = None  # type: ignore[assignment]
    assert workers.sweep({}, None, ctx)["documents_marked"] == 0


def test_every_sweep_reports_the_kill_switch_while_it_is_off(
    ctx: TestContext,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emit = workers._emit_metric

    def published() -> list[Any]:
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith('{"_aws"')]
        return [
            (x["_aws"]["CloudWatchMetrics"][0]["Namespace"], x["GenAiDisabled"]) for x in lines if "GenAiDisabled" in x
        ]

    assert workers.sweep({}, None, ctx)["genai_disabled"] is False
    assert published() == []  # no namespace, no metric
    ctx.settings = replace(ctx.settings, metrics_namespace="AgenticInsightsRadar/air")
    assert workers.sweep({}, None, ctx)["genai_disabled"] is False
    assert published() == [("AgenticInsightsRadar/air", 0)]
    ctx.modules.set_andon(False, "incident", "user:a")
    assert workers.sweep({}, None, ctx)["genai_disabled"] is True
    assert workers.sweep({}, None, ctx)["genai_disabled"] is True  # a state, raised for as long as it is off
    assert published() == [("AgenticInsightsRadar/air", 1)] * 2
    ctx.modules.set_andon(True, None, "user:a")
    assert workers.sweep({}, None, ctx)["genai_disabled"] is False
    assert published() == [("AgenticInsightsRadar/air", 0)]

    # A read that fails in any way (a botocore timeout is not a ClientError) counts as off and is logged
    # (code review cb7381a7 M2).
    def unreadable(cached: bool = False) -> Any:
        raise ReadTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com")

    ctx.modules.andon = unreadable  # type: ignore[method-assign]
    assert workers.sweep({}, None, ctx)["genai_disabled"] is True
    assert published() == [("AgenticInsightsRadar/air", 1)]
    assert "sweep.andon_unreadable" in caplog.text

    # It is reported first: a later step that ends the sweep outright (a Lambda timeout) still finds it
    # published (code review c45f4d4f M-b).
    class Killed(BaseException):
        pass

    def dispatch_killed() -> Any:
        raise Killed()

    ctx.module_service.sweep = dispatch_killed  # type: ignore[method-assign]
    with pytest.raises(Killed):
        workers.sweep({}, None, ctx)
    assert published() == [("AgenticInsightsRadar/air", 1)]

    # A metric that cannot be published is logged, and the sweep reports the state it read in its
    # result (port Leo 6f762c27; code review f9f0706a L1, L2; 6be327b4 NIT).
    def emit_fails(*args: Any) -> None:
        raise OSError("stdout closed")

    del ctx.modules.andon  # the real reader again
    assert ctx.modules.andon().genai_enabled is True
    ctx.module_service.sweep = lambda: []  # type: ignore[method-assign]
    monkeypatch.setattr(workers, "_emit_metric", emit_fails)
    caplog.clear()
    assert workers.sweep({}, None, ctx)["genai_disabled"] is False
    assert "sweep.andon_unpublished" in caplog.text
    ctx.modules.set_andon(False, "incident", "user:a")
    assert workers.sweep({}, None, ctx)["genai_disabled"] is True

    # A step that fails outright still reports a bool: off (code review d6305c02 N2). The real emitter is
    # back, so a GenAiDisabled metric from any other step would show (port Leo e7cc6fd8; code review
    # 8e9ded41 L1).
    def andon_step_fails(c: Any) -> bool:
        raise RuntimeError("a step that fails")

    ctx.modules.set_andon(True, None, "user:a")
    monkeypatch.setattr(workers, "_emit_metric", emit)
    capsys.readouterr()
    monkeypatch.setattr(workers, "_report_andon", andon_step_fails)
    assert workers.sweep({}, None, ctx)["genai_disabled"] is True
    assert published() == []


def test_tool_branches_without_optional_inputs(ctx: TestContext) -> None:
    api = Client(Application(ctx))
    ensure_running(ctx, "trend", "r")  # progress writes need a live run
    tok = ctx.tokens.issue("trend", "r", ctx.modules.get("trend").tools, 600)
    s, body = api.tool("run_context", tok)
    assert s == 200 and "product" not in body["result"]
    s, body = api.tool("progress_update", tok, {"remaining": 3})
    assert s == 200 and body["result"]["remaining_history"] == [3]


def test_product_without_urls_and_resync_without_crawl(ctx: TestContext) -> None:
    p = ctx.products.create(ProductProfile("", "DeskPro", "Desk"), "u")
    assert p.web_status is IngestionStatus.NONE
    ctx.products.update(p.id, {"summary": "Standing desk"}, 1)
    ctx.products.resync(p.id)


def test_schema_update_with_renames_via_api(ctx: TestContext) -> None:
    api = Client(Application(ctx))
    api.call("POST", "/api/radars", {"slug": "r", "name": "R", "template": "competitor_landscape"})
    s, r, _ = api.call("GET", "/api/radars/r")
    schema = r["schema"]
    sectors = [d["name"] for d in schema["sectors"]]
    api.call(
        "PUT",
        "/api/radars/r/entries",
        {
            "entries": [{"key": "k", "title": "Acme", "sector": sectors[0], "ring": schema["rings"][0]["name"]}],
            "expected_version": 1,
        },
    )
    new = {**schema, "sectors": ["Core", *sectors[1:]]}
    s, out, _ = api.call(
        "PUT",
        "/api/radars/r/schema",
        {"schema": new, "expected_version": 2, "renames": {"sector": {sectors[0]: "Core"}}},
    )
    assert s == 200, out
    assert api.call("GET", "/api/radars/r")[1]["entries"][0]["sector"] == "Core"


def test_radar_meta_write_reraises_unexpected_errors(ops_table: Any, clock: FixedClock) -> None:
    owner = Principal(PrincipalKind.USER, "own", Role.EDITOR, "owner@example.com")
    store = MemoryBlobStore()
    RadarService(ops_table, store, clock).create(owner, "r", "R", template="blank")
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError):
        RadarService(Chaos(ops_table, {"put_item": THROTTLE}), store, clock).update_meta(owner, "r", {"name": "R2"}, 1)


def test_hc123_escaped_markup_is_decoded_once_when_there_is_no_real_tag() -> None:
    from insights_radar.core.html import HtmlSanitizer

    copied = "&lt;p&gt;Now &lt;strong&gt;first&lt;/strong&gt;&lt;/p&gt;"
    assert HtmlSanitizer.sanitize(copied) == "<p>Now <strong>first</strong></p>"
    # Escaped tags that are not allowed stay text, as do comparisons, and real markup is left alone.
    for kept in ("&lt;script&gt;x&lt;/script&gt;", "5 &lt; 6 &amp;&amp; 7 &gt; 3", "<p>&lt;p&gt; literal</p>"):
        assert HtmlSanitizer.sanitize(kept) == kept
    for s in (copied, "&lt;script&gt;x&lt;/script&gt;"):
        once = HtmlSanitizer.sanitize(s)
        assert HtmlSanitizer.sanitize(once) == once
