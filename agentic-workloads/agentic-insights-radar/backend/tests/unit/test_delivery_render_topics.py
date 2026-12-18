# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Watched topics in a delivered digest: shown after the watched records, headed by the topic's own words, never
linked and escaped like any title, and the section's wording names what it holds."""

from __future__ import annotations

import json
from typing import Any

from insights_radar.insights.delivery_render import EmailRenderer, SlackRenderer
from tests.unit.test_delivery_render import EVIL, content, row


def topic(words: str, rows: list[dict[str, Any]], count: int | None = None) -> dict[str, Any]:
    n = len(rows) if count is None else count
    return {"topic": {"id": "0" * 16, "topic": words}, "new": rows, "count": n, "judged": True}


def watched(i: int) -> dict[str, Any]:
    return {"node": row(i, "Acme", "organization"), "new": [row(i + 10)], "count": 1}


def _digest(watched_records: list[dict[str, Any]], topics: list[dict[str, Any]]) -> Any:
    total = sum(w["count"] for w in watched_records) + sum(t["count"] for t in topics)
    return content({"watched": watched_records, "watched_topics": topics, "total": total})


def _texts(msg: dict[str, Any]) -> list[str]:
    return [b["text"]["text"] for b in msg["blocks"] if b["type"] == "section"]


def test_topics_alone_head_their_own_section_in_slack_and_email() -> None:
    c = _digest([], [topic("port congestion", [row(1), row(2)]), topic("empty", [], 0)])
    assert c.watched_heading == "Watched topics" and c.watched_noun == "watched topic"
    texts = _texts(SlackRenderer().render(c))
    (section,) = [t for t in texts if t.startswith("*Watched topics*")]
    assert 'Topic "port congestion"*: 2 new' in section and "empty" not in section  # a topic with nothing is left out
    assert "Title 1" in section and "Title 2" in section
    mail = EmailRenderer().render(c, "https://u.example/x", "https://app.example.com/whats-new")
    assert 'Watched topics\nTopic "port congestion": 2 new' in mail.text
    assert '<h2 style="font-size:16px">Watched topics</h2>' in mail.html
    assert '<h3 style="font-size:14px">Topic &quot;port congestion&quot;: 2 new</h3>' in mail.html  # not a link


def test_records_and_topics_share_one_section_records_first() -> None:
    c = _digest([watched(1)], [topic("tariffs", [row(5)])])
    assert c.watched_heading == "Watched records and topics" and c.watched_noun == "watched item"
    (section,) = [t for t in _texts(SlackRenderer().render(c)) if t.startswith("*Watched records and topics*")]
    assert section.index("Acme 1") < section.index('Topic "tariffs"')
    mail = EmailRenderer().render(c, "https://u.example/x", "https://app.example.com/whats-new")
    assert mail.text.index("Acme 1") < mail.text.index('Topic "tariffs"')


def test_without_topics_the_wording_is_unchanged() -> None:
    c = _digest([watched(1)], [])
    assert c.watched_heading == "Watched records" and c.watched_noun == "watched record"
    assert content({}).watched_heading == "Watched records"  # nothing watched at all: the old wording


def test_a_topic_heading_is_escaped_and_never_a_link() -> None:
    c = _digest([], [topic(EVIL, [row(1)])])
    text = json.dumps(SlackRenderer().render(c))
    assert "<!channel>" not in text and "<@U0123456789>" not in text and "<https://evil" not in text
    assert "\u202e" not in text and "\\u202e" not in text
    mail = EmailRenderer().render(c, "https://u.example/x", "https://app.example.com/whats-new")
    assert "<script>" not in mail.html and "https://evil.example" not in mail.html.replace("&quot;", "")
    assert '<a href="https://evil' not in mail.html


def test_a_topic_with_more_than_it_shows_says_so() -> None:
    c = _digest([], [topic("ports", [row(1)], count=4)])
    mail = EmailRenderer().render(c, "https://u.example/x", "https://app.example.com/whats-new")
    assert "... and more in the app" in mail.text
    section = next(t for t in _texts(SlackRenderer().render(c)) if t.startswith("*Watched topics*"))
    assert "4 new" in section


def test_a_topic_says_how_many_matches_the_judge_did_not_check() -> None:
    t = {**topic("port congestion", [row(1)]), "unjudged": 3}
    c = _digest([], [t, topic("tariffs", [row(2)])])
    texts = _texts(SlackRenderer().render(c))
    (section,) = [s for s in texts if s.startswith("*Watched topics*")]
    assert 'Topic "port congestion" (3 more near it not checked)' in section  # code review a98dfa5b N3
    assert 'Topic "tariffs"*' in section  # none unchecked: no note
    mail = EmailRenderer().render(c, "https://u.example/x", "https://app.example.com/whats-new")
    assert 'Topic "port congestion" (3 more near it not checked): 1 new' in mail.text
