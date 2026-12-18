# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Topic watches in delivered digests: a person's email carries the records near their topics, after the
relevance judge; a Slack channel post leaves topics out; a judge that fails keeps the similarity matches."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.insights.delivery_runner import DeliveryRunner
from insights_radar.insights.topic_judge import Candidate, Verdict

from .delivery_matrix_support import World, build_world


class FakeJudge:
    """Keeps the candidates whose title holds ``keep``; ``None`` answers as a spent budget or a failed call."""

    def __init__(self, keep: str | None) -> None:
        self.keep = keep
        self.calls: list[tuple[str, list[str]]] = []

    def judge(self, topic: str, candidates: Sequence[Candidate], subject: str | None = None) -> list[Verdict] | None:
        self.calls.append((topic, [c.title for c in candidates]))
        if self.keep is None:
            return None
        return [Verdict(c.id, "about the topic") for c in candidates if self.keep in c.title]


@pytest.fixture
def w(cypher: Any, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> World:
    return build_world(cypher, ops_table, clock, monkeypatch, "full")


def watch_topic(w: World, role: str = "viewer") -> dict[str, Any]:
    s, b, _ = w.call("POST", "/api/me/watches/topics", {"topic": "port congestion"}, role=role)
    assert s == 201, b
    return dict(b)


def near_records(w: World) -> None:
    w.signal("Port congestion at Rotterdam", summary="port congestion")
    w.signal("Port congestion eases", summary="port congestion")
    w.signal("Bakery prices", summary="sourdough loaves")


def prepared_topics(w: World, did: str, role: str = "viewer") -> list[dict[str, Any]]:
    prepared = DeliveryRunner.of(w.ctx).prepare(w.stored(role, did))
    return list(prepared.content.digest["watched_topics"])


def test_an_email_digest_holds_the_judged_records_near_each_topic(w: World) -> None:
    judge = FakeJudge(keep="Rotterdam")
    w.ctx.topic_judge = judge  # type: ignore[attr-defined]
    topic = watch_topic(w)
    d = w.made("viewer", "email")
    w.later(minutes=1)
    near_records(w)
    w.later(minutes=6)  # past TOPIC_INDEX_LAG: the index has caught up
    (t,) = prepared_topics(w, str(d["id"]))
    assert t["topic"]["id"] == topic["id"] and t["judged"] is True
    assert [r["title"] for r in t["new"]] == ["Port congestion at Rotterdam"] and t["count"] == 1
    assert t["new"][0]["reason"] == "about the topic"
    # The judge saw only the similarity matches, never the far record.
    ((asked, titles),) = judge.calls
    assert asked == "port congestion" and "Bakery prices" not in titles and len(titles) == 2
    w.send("viewer", str(d["id"]))
    text = w.delivered_text("email")
    assert "Watched topics" in text and 'Topic "port congestion"' in text
    # Both are new signals; only the kept one shows a second time, under the topic (in each part).
    assert text.count("Port congestion at Rotterdam") == text.count("Port congestion eases") + 2


def test_a_failed_judge_keeps_the_similarity_matches(w: World) -> None:
    w.ctx.topic_judge = FakeJudge(keep=None)  # type: ignore[attr-defined]
    watch_topic(w)
    d = w.made("viewer", "email")
    w.later(minutes=1)
    near_records(w)
    w.later(minutes=6)  # past TOPIC_INDEX_LAG: the index has caught up
    (t,) = prepared_topics(w, str(d["id"]))
    assert t["judged"] is False and t["count"] == 2
    assert sorted(r["title"] for r in t["new"]) == ["Port congestion at Rotterdam", "Port congestion eases"]
    assert all("reason" not in r for r in t["new"])


def test_a_judge_that_keeps_nothing_leaves_the_topic_out_of_the_message(w: World) -> None:
    w.ctx.topic_judge = FakeJudge(keep="nothing like this")  # type: ignore[attr-defined]
    watch_topic(w)
    d = w.made("viewer", "email")
    w.later(minutes=1)
    near_records(w)
    w.signal("Unrelated news")  # something else new, so the digest is still sent
    w.later(minutes=6)  # past TOPIC_INDEX_LAG: the index has caught up
    (t,) = prepared_topics(w, str(d["id"]))
    assert t["judged"] is True and t["count"] == 0 and t["new"] == []
    w.send("viewer", str(d["id"]))
    assert "Watched topics" not in w.delivered_text("email")


def test_a_slack_channel_post_leaves_topics_out(w: World) -> None:
    judge = FakeJudge(keep="Rotterdam")
    w.ctx.topic_judge = judge  # type: ignore[attr-defined]
    watch_topic(w)
    d = w.made("viewer", "slack_channel")
    w.later(minutes=1)
    near_records(w)
    w.later(minutes=6)  # past TOPIC_INDEX_LAG: the index has caught up
    assert prepared_topics(w, str(d["id"])) == []
    w.send("viewer", str(d["id"]))
    text = w.delivered_text("slack_channel")
    assert 'Topic "port congestion"' not in text and "Watched topics" not in text
    assert judge.calls == []  # no model call for a channel


def test_another_persons_topics_stay_out_of_my_digest(w: World) -> None:
    w.ctx.topic_judge = FakeJudge(keep="Port")  # type: ignore[attr-defined]
    watch_topic(w, role="editor")
    d = w.made("viewer", "email")
    w.later(minutes=1)
    near_records(w)
    w.later(minutes=6)  # past TOPIC_INDEX_LAG: the index has caught up
    assert prepared_topics(w, str(d["id"])) == []
