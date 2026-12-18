# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Topic watches through the API (CTR /subscriptions and /subscriptions/simulate)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from insights_radar.api.app import Application
from insights_radar.core.clock import FixedClock
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.insights import topics as topics_mod
from tests.integration.harness import Client, TestContext

BASE = "/api/me/watches/topics"


@pytest.fixture
def ctx(cypher: Any, ops_table: Any, clock: FixedClock) -> TestContext:
    return TestContext(cypher, ops_table, clock)


@pytest.fixture
def api(ctx: TestContext) -> Client:
    return Client(Application(ctx))


def test_a_reader_manages_their_own_topics(api: Client, monkeypatch: Any) -> None:
    s, b, _ = api.call("GET", BASE, role="viewer")
    assert s == 200 and b["items"] == []
    s, w, _ = api.call("POST", BASE, {"topic": "port congestion", "threshold": 0.4}, role="viewer")
    assert s == 201 and w["topic"] == "port congestion" and w["threshold"] == 0.4 and len(w["id"]) == 16
    assert [i["id"] for i in api.call("GET", BASE, role="viewer")[1]["items"]] == [w["id"]]
    assert api.call("GET", BASE, role="editor")[1]["items"] == []  # per person
    # The same topic again, in any case, is refused.
    assert api.call("POST", BASE, {"topic": "Port Congestion"}, role="viewer")[0] == 400
    s, b, _ = api.call("PATCH", f"{BASE}/{w['id']}", {"types": ["signal"]}, role="viewer")
    assert s == 200 and b["types"] == ["signal"] and b["threshold"] == 0.4
    # Another reader's topic is not found, for changing or removing.
    assert api.call("PATCH", f"{BASE}/{w['id']}", {"threshold": 0.9}, role="editor")[0] == 404
    assert api.call("DELETE", f"{BASE}/{w['id']}", role="editor")[0] == 404
    s, b, _ = api.call("DELETE", f"{BASE}/{w['id']}", role="viewer")
    assert s == 200
    assert api.call("DELETE", f"{BASE}/{w['id']}", role="viewer")[0] == 404
    assert api.call("GET", BASE, role="viewer")[1]["items"] == []
    monkeypatch.setattr(topics_mod, "MAX_TOPICS", 1)
    assert api.call("POST", BASE, {"topic": "a"}, role="viewer")[0] == 201
    assert api.call("POST", BASE, {"topic": "b"}, role="viewer")[0] == 400  # over the limit


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"topic": ""},
        {"topic": "   "},
        {"topic": "x" * (topics_mod.TOPIC_MAX + 1)},
        {"topic": "x", "threshold": 2},
        {"topic": "x", "threshold": -0.1},
        {"topic": "x", "threshold": True},
        {"topic": "x", "types": ["nope"]},
        {"topic": "x", "types": "signal"},
        {"topic": "x", "extra": 1},
        [],
        "text",
    ],
)
def test_bad_topics_are_refused(api: Client, body: Any) -> None:
    assert api.call("POST", BASE, body, role="viewer")[0] == 400


def test_a_bad_change_is_refused_and_leaves_the_topic(api: Client) -> None:
    w = api.call("POST", BASE, {"topic": "tariffs"}, role="viewer")[1]
    for body in ({"threshold": 5}, {"types": ["nope"]}, {"extra": 1}, {"topic": ""}):
        assert api.call("PATCH", f"{BASE}/{w['id']}", body, role="viewer")[0] == 400, body
    assert api.call("GET", BASE, role="viewer")[1]["items"] == [w]


@pytest.mark.parametrize("tid", ["nope", "a" * 15 + "g", "A" * 16, "a" * 17])
def test_a_malformed_topic_id_is_not_found(api: Client, tid: str) -> None:
    assert api.call("PATCH", f"{BASE}/{tid}", {"threshold": 0.5}, role="viewer")[0] == 404
    assert api.call("DELETE", f"{BASE}/{tid}", role="viewer")[0] == 404


def test_simulate_shows_near_records_the_reader_may_see(api: Client, ctx: TestContext) -> None:
    ctx.graph.create(Node(id="", type=NodeType.SIGNAL, title="Port congestion", summary="port congestion"), "u")
    ctx.graph.create(Node(id="", type=NodeType.GAP, title="Port congestion", summary="port congestion"), "u")
    ctx.graph.create(Node(id="", type=NodeType.SIGNAL, title="Bakery prices", summary="sourdough loaves"), "u")
    ctx.clock.advance(timedelta(minutes=5))
    s, b, _ = api.call("POST", f"{BASE}/simulate", {"topic": "port congestion"}, role="viewer")
    assert s == 200 and b["judged"] is False and b["note"]
    # A viewer does not see gaps; every item clears the threshold.
    assert [i["type"] for i in b["items"]] == ["signal"]
    assert all(i["similarity"] >= b["threshold"] for i in b["items"])
    s, b, _ = api.call("POST", f"{BASE}/simulate", {"topic": "port congestion"}, role="editor")
    assert sorted(i["type"] for i in b["items"]) == ["gap", "signal"] and b["count"] == 2
    s, b, _ = api.call("POST", f"{BASE}/simulate", {"topic": "port congestion", "types": ["gap"]}, role="editor")
    assert [i["type"] for i in b["items"]] == ["gap"]
    # A window that starts after the records finds none.
    since = ctx.clock.now().isoformat().replace("+00:00", "Z")
    s, b, _ = api.call("POST", f"{BASE}/simulate", {"topic": "port congestion", "since": since}, role="editor")
    assert s == 200 and b["items"] == []


def test_the_digest_shows_new_records_near_each_topic(api: Client, ctx: TestContext) -> None:
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert s == 200 and b["watched_topics"] == []  # no topics: no search
    s, w, _ = api.call("POST", BASE, {"topic": "port congestion"}, role="viewer")
    s, w2, _ = api.call("POST", BASE, {"topic": "port congestion", "types": ["gap"]}, role="editor")
    since = ctx.clock.now().isoformat().replace("+00:00", "Z")
    ctx.clock.advance(timedelta(minutes=1))
    ctx.graph.create(Node(id="", type=NodeType.SIGNAL, title="Port congestion", summary="port congestion"), "u")
    ctx.graph.create(Node(id="", type=NodeType.GAP, title="Port congestion", summary="port congestion"), "u")
    ctx.graph.create(Node(id="", type=NodeType.SIGNAL, title="Bakery prices", summary="sourdough loaves"), "u")
    ctx.clock.advance(timedelta(minutes=5))
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer", query={"since": since})
    assert s == 200
    (t,) = b["watched_topics"]
    assert t["topic"]["id"] == w["id"] and t["judged"] is False and "error" not in t
    # A viewer does not see the gap; the bakery record is not near the topic.
    assert [r["type"] for r in t["new"]] == ["signal"] and t["count"] == 1
    assert all(r["similarity"] >= w["threshold"] for r in t["new"])
    assert b["total"] >= 1
    # Another person's topic, and its type filter.
    s, b, _ = api.call("GET", "/api/me/digest", role="editor", query={"since": since})
    (t,) = b["watched_topics"]
    assert t["topic"]["id"] == w2["id"] and [r["type"] for r in t["new"]] == ["gap"]
    # A window after the records finds nothing near the topic.
    later = ctx.clock.now().isoformat().replace("+00:00", "Z")
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer", query={"since": later})
    assert b["watched_topics"][0]["count"] == 0 and b["watched_topics"][0]["new"] == []


def test_a_record_too_new_for_one_digest_is_in_the_next(api: Client, ctx: TestContext) -> None:
    """Consecutive digests' topic windows join up with the index lag applied (code review a98dfa5b N7)."""
    api.call("POST", BASE, {"topic": "port congestion"}, role="viewer")
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    api.call("POST", "/api/me/digest/read", {"upto": b["until"]}, role="viewer")
    ctx.clock.advance(timedelta(minutes=1))
    ctx.graph.create(Node(id="", type=NodeType.SIGNAL, title="Port congestion", summary="port congestion"), "u")
    ctx.clock.advance(timedelta(minutes=2))  # inside the lag: the index may not hold it yet
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert s == 200 and b["watched_topics"][0]["count"] == 0
    api.call("POST", "/api/me/digest/read", {"upto": b["until"]}, role="viewer")
    ctx.clock.advance(timedelta(minutes=6))
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    (t,) = b["watched_topics"]
    assert [r["title"] for r in t["new"]] == ["Port congestion"]  # the next window starts where the last one ended
    api.call("POST", "/api/me/digest/read", {"upto": b["until"]}, role="viewer")
    ctx.clock.advance(timedelta(minutes=6))
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert b["watched_topics"][0]["count"] == 0  # and it is not shown twice


def test_the_digest_charges_the_bedrock_limit_only_for_a_reader_with_topics(
    api: Client, ctx: TestContext, monkeypatch: Any
) -> None:
    from insights_radar.core.ratelimit import RateLimiter

    buckets: list[str] = []
    real = RateLimiter.hit

    def hit(self: RateLimiter, subject: str, bucket: str, **kw: Any) -> int:
        buckets.append(bucket)
        return real(self, subject, bucket, **kw)

    monkeypatch.setattr(RateLimiter, "hit", hit)
    s, _, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert s == 200 and "bedrock" not in buckets  # no topics: no embedding, no charge
    api.call("POST", BASE, {"topic": "port congestion"}, role="viewer")
    buckets.clear()
    s, _, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert s == 200 and buckets.count("bedrock") == 1  # code review 4ff7d95d #5


def test_a_used_up_bedrock_limit_fails_only_the_topics(api: Client, ctx: TestContext, monkeypatch: Any) -> None:
    from insights_radar.core.errors import RateLimitedError
    from insights_radar.core.ratelimit import RateLimiter

    real = RateLimiter.hit

    def hit(self: RateLimiter, subject: str, bucket: str, **kw: Any) -> int:
        if bucket == "bedrock":
            raise RateLimitedError("slow down")
        return real(self, subject, bucket, **kw)

    api.call("POST", BASE, {"topic": "port congestion"}, role="viewer")
    monkeypatch.setattr(RateLimiter, "hit", hit)
    s, b, _ = api.call("GET", "/api/me/digest", role="viewer")
    assert s == 200 and "new" in b and "watched" in b  # the rest of the digest is still served
    (t,) = b["watched_topics"]
    assert (t["error"], t["reason"], t["new"], t["count"]) == (True, "rate_limited", [], 0)  # code review b0a3d890 #4


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"topic": "x", "since": "soon"},
        {"topic": "x", "since": "2099-01-01T00:00:00Z"},
        {"topic": "x", "extra": "y"},
        {"topic": "x", "threshold": 3},
    ],
)
def test_a_bad_simulate_is_refused(api: Client, body: dict[str, Any]) -> None:
    assert api.call("POST", f"{BASE}/simulate", body, role="viewer")[0] == 400


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", BASE),
        ("POST", BASE),
        ("POST", f"{BASE}/simulate"),
        ("PATCH", f"{BASE}/0123456789abcdef"),
        ("DELETE", f"{BASE}/0123456789abcdef"),
    ],
)
def test_topic_routes_need_a_signed_in_caller(api: Client, method: str, path: str) -> None:
    assert api.call(method, path, {}, role="anon")[0] == 401
