# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Digest fields end to end, as a user and an administrator would meet them: an administrator marks a list's
fields for the digest through the API, the module writes records with them, and the Slack channel post and the
email show the line under each record (relevance cycle 2)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.graph.registry import NodeType
from insights_radar.insights.delivery_runner import DeliveryRunner

from .delivery_matrix_support import World, build_world

SCHEMA = [
    {
        "key": "affected_goods",
        "label": "Affects",
        "type": "string_list",
        "filter": True,
        "digest": True,
        "values": [
            {"value": "user_terminals", "label": "User terminals"},
            {"value": "gateways", "label": "Gateways and ground stations"},
        ],
    },
    {"key": "why_it_matters", "label": "Why it matters", "type": "text", "max_len": 120, "digest": True},
    {"key": "urgency", "label": "Urgency", "type": "enum", "values": [{"value": "act_now", "label": "Act now"}]},
]


@pytest.fixture
def w(cypher: Any, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch) -> World:
    return build_world(cypher, ops_table, clock, monkeypatch, "full")


def mark_fields(w: World, schema: list[dict[str, Any]] = SCHEMA) -> tuple[int, Any]:
    version = w.ctx.modules.get("signal").version
    s, body, _ = w.call("PATCH", "/api/modules/signal", {"version": version, "attribute_schema": schema})
    return s, body


def record(w: World, title: str, attrs: dict[str, Any] | None = None, module: str | None = "signal") -> None:
    w.signal(title, module=module, attributes=attrs or {})


def test_an_admin_marks_fields_and_the_api_keeps_the_flag(w: World) -> None:
    s, body = mark_fields(w)
    assert s == 200, body
    s, got, _ = w.call("GET", "/api/modules/signal")
    fields = {f["key"]: f for f in got["attribute_schema"]}
    assert fields["affected_goods"]["digest"] is True and fields["why_it_matters"]["digest"] is True
    assert "digest" not in fields["urgency"]


def test_a_third_digest_field_or_a_date_is_refused_with_the_reason(w: World) -> None:
    three = [*SCHEMA[:2], {**SCHEMA[2], "digest": True}]
    s, body = mark_fields(w, three)
    assert s == 400 and "at most 2 fields in a digest" in json.dumps(body)
    s, body = mark_fields(w, [{"key": "effective_date", "type": "date", "digest": True}])
    assert s == 400 and "can be shown in a digest" in json.dumps(body)


@pytest.mark.parametrize("kind", ["slack_channel", "email"])
def test_the_digest_shows_the_line_under_each_record_that_has_it(w: World, kind: str) -> None:
    assert mark_fields(w)[0] == 200
    d = w.made("viewer", kind)
    w.later(minutes=1)
    record(
        w,
        "US: duty on HS 8517.62",
        {
            "affected_goods": ["user_terminals", "gateways"],
            "why_it_matters": "Terminals and gateway modems pay the new duty.",
        },
    )
    record(w, "Older record without fields")
    w.later(minutes=1)
    w.send("viewer", str(d["id"]))
    text = w.delivered_text(kind)
    line = "Affects: User terminals, Gateway"
    assert line in text and "Why it matters: Terminals and gateway modems pay the new duty." in text
    assert text.count("Affects:") == (2 if kind == "email" else 1)  # once per part; the older record has none


def test_records_from_a_list_without_digest_fields_show_no_line(w: World) -> None:
    assert mark_fields(w)[0] == 200
    d = w.made("viewer", "slack_channel")
    w.later(minutes=1)
    w.node(NodeType.TREND, "A theme", module="trend", attributes={"affected_goods": ["gateways"]})
    w.later(minutes=1)
    w.send("viewer", str(d["id"]))
    assert "Affects" not in w.delivered_text("slack_channel")


def test_untrusted_field_text_cannot_mention_or_link(w: World) -> None:
    assert mark_fields(w)[0] == 200
    d = w.made("viewer", "slack_channel")
    w.later(minutes=1)
    record(
        w,
        "Hostile",
        {"affected_goods": ["user_terminals"], "why_it_matters": "<!channel> see https://evil.example now"},
    )
    w.later(minutes=1)
    w.send("viewer", str(d["id"]))
    post = json.dumps(w.posts()[-1])
    assert "<!channel>" not in post and "https://evil.example" not in post
    assert "https[:]//evil[.]example" in post


def test_the_in_app_digest_rows_stay_small(w: World) -> None:
    """The in-app digest carries no attributes; only a delivery reads the digest fields (cycle 3 #1)."""
    assert mark_fields(w)[0] == 200
    record(w, "Visible", {"affected_goods": ["gateways"], "why_it_matters": "Gateways need a new approval."})
    s, body, _ = w.call("GET", "/api/me/digest", role="viewer")
    assert s == 200, body
    rows = [r for rows in body["new"].values() for r in rows]
    mine = next(r for r in rows if r["title"] == "Visible")
    assert "attributes" not in mine and "module" not in mine


def test_a_delivery_reads_only_the_digest_fields(w: World) -> None:
    assert mark_fields(w)[0] == 200
    d = w.made("viewer", "slack_channel")
    w.later(minutes=1)
    record(w, "Wide", {"affected_goods": ["gateways"], "urgency": "act_now", "why_it_matters": "x " * 10})
    w.later(minutes=1)
    prepared = DeliveryRunner.of(w.ctx).prepare(w.stored("viewer", str(d["id"])))
    rows = [r for rows in prepared.content.digest["new"].values() for r in rows]
    wide = next(r for r in rows if r["title"] == "Wide")
    assert wide["module"] == "signal" and set(wide["attributes"]) == {"affected_goods", "why_it_matters"}
