# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The digest's topic section: layer 1 in the app, the judge's verdict in a delivery, and one failing topic never
stopping the digest."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, cast

import pytest

from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.insights.topic_judge import MAX_CANDIDATES, Candidate, Verdict
from insights_radar.insights.topics import JUDGE_SECONDS, PER_TOPIC, TOPIC_TYPES, TopicMatch, TopicWatch, topic_section


def _watch(wid: str, topic: str, types: tuple[NodeType, ...] = TOPIC_TYPES) -> TopicWatch:
    return TopicWatch(id=wid, topic=topic, threshold=0.4, types=types, label="", at="2026-12-01T00:00:00.000Z")


def _match(i: int, similarity: float = 0.8) -> TopicMatch:
    node = Node(
        id=f"signal/s{i}", type=NodeType.SIGNAL, title=f"S{i}", summary="x" * 400, updated_at=f"2026-12-1{i % 10}"
    )
    return TopicMatch(node, similarity)


class Matcher:
    def __init__(self, found: dict[str, list[TopicMatch]], fail: str = "") -> None:
        self.found = found
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def matches(self, topic: str, threshold: float, types: Any, **kw: Any) -> list[TopicMatch]:
        self.calls.append({"topic": topic, "threshold": threshold, "types": tuple(types), **kw})
        if topic == self.fail:
            raise RuntimeError("index down")
        return self.found.get(topic, [])


class Judge:
    def __init__(self, keep: dict[str, str] | None) -> None:
        self.keep = keep
        self.seen: list[tuple[str, list[Candidate]]] = []
        self.subjects: list[str | None] = []

    def judge(self, topic: str, candidates: Sequence[Candidate], subject: str | None = None) -> list[Verdict] | None:
        self.seen.append((topic, list(candidates)))
        self.subjects.append(subject)
        if self.keep is None:
            return None
        return [Verdict(c.id, self.keep[c.id]) for c in candidates if c.id in self.keep]


def _hidden(n: Node) -> bool:
    return False


def test_without_a_judge_each_topic_lists_its_layer_1_matches() -> None:
    matcher = Matcher({"ports": [_match(i, 0.81234) for i in range(PER_TOPIC + 2)]})
    unseen = frozenset({NodeType.GAP})
    section = topic_section(
        [_watch("a" * 16, "ports"), _watch("b" * 16, "bread", (NodeType.TREND,))],
        cast(Any, matcher),
        hidden=_hidden,
        unseen=unseen,
    )
    out = section("2026-12-01T00:00:00.000Z", "2026-12-17T00:00:00.000Z")
    assert [t["topic"]["topic"] for t in out] == ["ports", "bread"]
    ports, bread = out
    assert ports["count"] == PER_TOPIC + 2 and len(ports["new"]) == PER_TOPIC and ports["judged"] is False
    row = ports["new"][0]
    assert row["similarity"] == 0.812 and len(row["summary"]) == 300 and "reason" not in row
    assert set(row) == {"id", "type", "title", "summary", "evidence_url", "updated_at", "similarity"}
    assert bread == {
        "topic": _watch("b" * 16, "bread", (NodeType.TREND,)).to_json(),
        "new": [],
        "count": 0,
        "judged": False,
    }
    first = matcher.calls[0]
    assert first["after"] == "2026-12-01T00:00:00.000Z" and first["until"] == "2026-12-17T00:00:00.000Z"
    assert first["unseen"] == unseen and first["hidden"] is _hidden and first["threshold"] == 0.4
    assert matcher.calls[1]["types"] == (NodeType.TREND,)


def test_a_topic_with_no_types_covers_every_type() -> None:
    matcher = Matcher({})
    topic_section([_watch("a" * 16, "ports", ())], cast(Any, matcher), hidden=_hidden)("a", "b")
    assert matcher.calls[0]["types"] == TOPIC_TYPES


def test_a_failing_topic_is_shown_empty_and_the_rest_go_on(caplog: pytest.LogCaptureFixture) -> None:
    matcher = Matcher({"ports": [_match(1)]}, fail="bread")
    with caplog.at_level(logging.WARNING):
        out = topic_section([_watch("b" * 16, "bread"), _watch("a" * 16, "ports")], cast(Any, matcher), hidden=_hidden)(
            "a", "b"
        )
    assert out[0]["error"] is True and out[0]["new"] == [] and out[0]["count"] == 0
    assert out[1]["count"] == 1 and "error" not in out[1]
    assert "topic_match_failed" in caplog.text and "RuntimeError" in caplog.text and "index down" not in caplog.text


def test_with_a_judge_only_the_kept_matches_stay_with_their_reasons() -> None:
    found = [_match(i) for i in range(MAX_CANDIDATES + 5)]
    judge = Judge(
        {"signal/s1": "names port delays", "signal/s3": "about congestion", f"signal/s{MAX_CANDIDATES + 2}": "x"}
    )
    out = topic_section(
        [_watch("a" * 16, "ports")], cast(Any, Matcher({"ports": found})), hidden=_hidden, judge=cast(Any, judge)
    )("a", "b")
    (ports,) = out
    assert ports["judged"] is True and ports["count"] == 2  # past MAX_CANDIDATES nothing is judged, so nothing kept
    assert ports["unjudged"] == 5  # and the entry says how many the judge never saw
    assert [(r["id"], r["reason"]) for r in ports["new"]] == [
        ("signal/s1", "names port delays"),
        ("signal/s3", "about congestion"),
    ]
    topic, candidates = judge.seen[0]
    assert topic == "ports" and len(candidates) == MAX_CANDIDATES
    assert candidates[0] == Candidate("signal/s0", "S0", "x" * 400)


def test_no_verdict_keeps_layer_1_and_no_matches_asks_no_judge() -> None:
    judge = Judge(None)
    out = topic_section(
        [_watch("a" * 16, "ports"), _watch("b" * 16, "bread")],
        cast(Any, Matcher({"ports": [_match(1), _match(2)]})),
        hidden=_hidden,
        judge=cast(Any, judge),
    )("a", "b")
    assert out[0]["judged"] is False and out[0]["count"] == 2 and all("reason" not in r for r in out[0]["new"])
    assert out[1]["count"] == 0
    assert [t for t, _ in judge.seen] == ["ports"]  # a topic with no matches costs no model call


def test_a_judge_that_keeps_nothing_leaves_the_topic_empty() -> None:
    out = topic_section(
        [_watch("a" * 16, "ports")],
        cast(Any, Matcher({"ports": [_match(1)]})),
        hidden=_hidden,
        judge=cast(Any, Judge({})),
    )("a", "b")
    assert out[0] == {**out[0], "judged": True, "new": [], "count": 0}


def test_judging_stops_after_its_time_and_names_the_reader() -> None:
    matcher = Matcher({t: [_match(1, 0.9)] for t in ("a", "b", "c")})
    judge = Judge({"signal/s1": "yes"})
    ticks = iter([0.0, 1.0, JUDGE_SECONDS + 1.0, JUDGE_SECONDS + 2.0])
    section = topic_section(
        [_watch("a" * 16, "a"), _watch("b" * 16, "b"), _watch("c" * 16, "c")],
        cast(Any, matcher),
        hidden=_hidden,
        judge=cast(Any, judge),
        subject="u1",
        clock=lambda: next(ticks),
    )
    out = section("2026-12-01T00:00:00.000Z", "2026-12-17T00:00:00.000Z")
    assert [t["judged"] for t in out] == [True, False, False]  # past the limit: layer 1, no call
    assert [t["count"] for t in out] == [1, 1, 1]
    assert [topic for topic, _ in judge.seen] == ["a"] and judge.subjects == ["u1"]


def test_a_digest_reads_at_most_max_topics_even_after_a_racing_create() -> None:
    from types import SimpleNamespace

    from insights_radar.insights.topics import MAX_TOPICS, topic_watches

    stored = [_watch(f"w{i}", f"topic {i}") for i in range(MAX_TOPICS + 1)]  # one past the cap, from a race
    matcher = Matcher({})
    ctx = SimpleNamespace(topics=SimpleNamespace(list=lambda subject: stored), topic_matcher=matcher)
    watches = topic_watches(ctx, judged=False)
    assert watches is not None
    out = watches("u", hidden=_hidden)("2026-12-01", "2026-12-02")
    assert len(out) == MAX_TOPICS and len(matcher.calls) == MAX_TOPICS
    assert out[-1]["topic"]["id"] == f"w{MAX_TOPICS - 1}"  # the newest one waits


def test_judging_stops_when_the_senders_run_is_nearly_over() -> None:
    judge = Judge({"signal/s1": "yes"})
    left = iter([60.0, 10.0])  # time left before the send reserve, per topic: enough, then less than one judge call
    out = topic_section(
        [_watch("w1", "a"), _watch("w2", "b")],
        cast(Any, Matcher({"a": [_match(1)], "b": [_match(1)]})),
        hidden=_hidden,
        judge=cast(Any, judge),
        remaining=lambda: next(left),
    )("2026-12-01", "2026-12-31")
    assert [t["judged"] for t in out] == [True, False] and len(judge.seen) == 1  # code review a98dfa5b N1


def test_a_refused_rate_limit_shows_the_topics_as_errors_and_searches_nothing() -> None:
    from types import SimpleNamespace

    from insights_radar.core.errors import RateLimitedError
    from insights_radar.insights.topics import topic_watches

    def refuse() -> None:
        raise RateLimitedError("slow down")

    matcher = Matcher({})
    stored = [_watch("w1", "a"), _watch("w2", "b")]
    ctx = SimpleNamespace(topics=SimpleNamespace(list=lambda subject: stored), topic_matcher=matcher)
    watches = topic_watches(ctx, judged=False)
    assert watches is not None
    out = watches("u", hidden=_hidden, charge=refuse)("2026-12-01", "2026-12-02")
    assert [(t["topic"]["id"], t["error"], t["reason"], t["new"]) for t in out] == [
        ("w1", True, "rate_limited", []),
        ("w2", True, "rate_limited", []),
    ]  # the reason lets the page hold Mark as read (code review b0a3d890 #2)
    assert matcher.calls == []  # code review a98dfa5b N2
    assert watches("u", hidden=_hidden, charge=lambda: None)("2026-12-01", "2026-12-02")[0].get("error") is None
