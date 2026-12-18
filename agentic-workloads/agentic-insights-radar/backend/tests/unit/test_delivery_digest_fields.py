# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Digest fields: a module's attributes marked ``digest`` show on one line under each record it wrote, in Slack and
email (the Leo Trade Ops ask, 17 Nov 2026: say which goods each regulatory change touches)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from insights_radar.core.errors import ValidationError
from insights_radar.insights.delivery_render import (
    FACT_ITEMS,
    FACT_TEXT_MAX,
    FACTS_MAX,
    DigestContent,
    EmailRenderer,
    SlackRenderer,
)
from insights_radar.insights.digest import digest_fields
from insights_radar.modules.attributes import DIGEST_MAX_FIELDS, parse_schema

UID = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
GOODS = [
    {"value": "user_terminals", "label": "User terminals"},
    {"value": "gateways", "label": "Gateway equipment"},
    {"value": "servers", "label": "Servers"},
    {"value": "chips", "label": "Chips"},
    {"value": "batteries", "label": "Batteries"},
    {"value": "cabling", "label": "Cabling"},
]
SCHEMA = [
    {"key": "affected_goods", "label": "Affects", "type": "string_list", "values": GOODS, "digest": True},
    {"key": "urgency", "label": "Urgency", "type": "enum", "values": [{"value": "act_now", "label": "Act now"}]},
    {"key": "why", "label": "Why", "type": "text", "digest": True},
]
EVIL = "<!channel> <@U0123456789> <https://evil.example|click> & go to http://x.example now"


def fields() -> dict[str, Any]:
    return {"regulatory-change": parse_schema(SCHEMA).digested()}


def row(i: int = 1, attrs: Any = None, module: str | None = "regulatory-change") -> dict[str, Any]:
    return {
        "id": f"signal/{UID[:-2]}{i:02d}",
        "type": "signal",
        "title": f"Title {i}",
        "summary": "A summary",
        "module": module,
        "attributes": attrs,
    }


def content(rows: list[dict[str, Any]], with_fields: bool = True) -> DigestContent:
    digest = {
        "since": "2026-11-19T00:00:00.000Z",
        "until": "2026-11-20T00:00:00.000Z",
        "new": {"signal": rows},
        "more": {},
        "labels": {},
        "watched": [],
        "total": len(rows),
    }
    return DigestContent(
        "Leo Radar",
        "https://app.example.com",
        digest,
        {"signal": "Regulatory changes"},
        ("signal",),
        fields() if with_fields else {},
    )


# ---- the schema flag ------------------------------------------------------------------------------------------


def test_the_digest_flag_is_parsed_and_published() -> None:
    schema = parse_schema(SCHEMA)
    assert [f.key for f in schema.digested()] == ["affected_goods", "why"]
    public = schema.to_public()
    assert [f.get("digest") for f in public] == [True, None, True]


def test_a_field_without_the_flag_is_published_as_before() -> None:
    """A schema stored by this build stays readable by a build without the flag (cycle 1 review #1): the key is
    written only when set, so a field that does not use it carries exactly the keys an older reader accepts."""
    older = {"key", "label", "type", "required", "filter", "sort", "help", "values", "max_items", "max_len"}
    public = parse_schema(SCHEMA[1:2]).to_public()
    assert set(public[0]) <= older


@pytest.mark.parametrize("ftype", ["date", "url", "number"])
def test_only_short_kinds_of_field_can_be_shown_in_a_digest(ftype: str) -> None:
    with pytest.raises(ValidationError) as err:
        parse_schema([{"key": "when", "type": ftype, "digest": True}])
    assert "can be shown in a digest" in str(err.value.details)


def test_the_digest_flag_must_be_a_boolean() -> None:
    with pytest.raises(ValidationError) as err:
        parse_schema([{"key": "why", "type": "text", "digest": "yes"}])
    assert "digest must be true or false" in str(err.value.details)


def test_at_most_two_fields_are_shown_in_a_digest() -> None:
    many = [{"key": f"f_{i}", "type": "text", "digest": True} for i in range(DIGEST_MAX_FIELDS + 1)]
    with pytest.raises(ValidationError) as err:
        parse_schema(many)
    assert f"at most {DIGEST_MAX_FIELDS} fields in a digest" in str(err.value.details)
    assert len(parse_schema(many[:DIGEST_MAX_FIELDS]).digested()) == DIGEST_MAX_FIELDS


def test_digest_fields_maps_each_module_with_digest_fields_by_slug() -> None:
    marked = SimpleNamespace(slug="regulatory-change", attribute_schema=parse_schema(SCHEMA))
    unmarked = SimpleNamespace(slug="themes", attribute_schema=parse_schema(SCHEMA[1:2]))
    bare = SimpleNamespace(slug="old", attribute_schema=None)
    out = digest_fields([marked, unmarked, bare])
    assert list(out) == ["regulatory-change"]
    assert [f.key for f in out["regulatory-change"]] == ["affected_goods", "why"]


def test_only_a_modules_own_outputs_carry_its_digest_fields() -> None:
    """Code review leo-relevance r39 #1: evidence and entities a module writes carry its slug and free attributes
    the schema never checked, so a delivery row shows the digest fields only for the module's own output kind."""
    from insights_radar.graph.model import Node
    from insights_radar.graph.registry import NodeType
    from insights_radar.insights.digest import _row, digest_outputs

    signal = SimpleNamespace(slug="regulatory-change", output_kind=NodeType.SIGNAL, insight_kind=None)
    custom = SimpleNamespace(slug="briefs", output_kind=NodeType.INSIGHT, insight_kind="brief")
    bare = SimpleNamespace(slug="old", output_kind=None)
    outputs = digest_outputs([signal, custom, bare])
    assert outputs == {"regulatory-change": ("signal", None), "briefs": ("insight", "brief")}
    keys = {("regulatory-change", "signal", None): ("why",), ("briefs", "insight", "brief"): ("why",)}
    attrs = {"why": "Duty rises."}

    def node(ntype: NodeType, module: str, kind: str | None = None) -> Node:
        return Node(
            id=f"{ntype.value}/{UID}", type=ntype, title="T", module=module, attributes=attrs, insight_kind=kind
        )

    assert _row(node(NodeType.SIGNAL, "regulatory-change"), keys)["attributes"] == attrs
    assert "attributes" not in _row(node(NodeType.FACT, "regulatory-change"), keys)
    assert _row(node(NodeType.INSIGHT, "briefs", "brief"), keys)["attributes"] == attrs
    assert "attributes" not in _row(node(NodeType.INSIGHT, "briefs", "other_kind"), keys)


# ---- the line ----------------------------------------------------------------------------------------------------


def test_choices_show_by_label_and_text_follows() -> None:
    c = content([])
    r = row(attrs={"affected_goods": ["user_terminals", "gateways"], "why": "Terminals need a new licence."})
    assert c.facts(r) == "Affects: User terminals, Gateway equipment \u00b7 Why: Terminals need a new licence."


def test_values_the_schema_does_not_declare_are_dropped_and_duplicates_shown_once() -> None:
    r = row(attrs={"affected_goods": ["made_up", "gateways", "gateways", 7, None]})
    assert content([]).facts(r) == "Affects: Gateway equipment"


def test_a_long_list_shows_the_first_items_and_counts_the_rest() -> None:
    r = row(attrs={"affected_goods": [g["value"] for g in GOODS]})
    shown = content([]).facts(r)
    labels = [g["label"] for g in GOODS]
    assert shown == f"Affects: {', '.join(labels[:FACT_ITEMS])} +{len(GOODS) - FACT_ITEMS}"


def test_long_text_is_cut_on_a_word_and_the_whole_line_is_capped() -> None:
    r = row(attrs={"why": "word " * 100})
    line = content([]).facts(r)
    assert line.startswith("Why: word")
    assert line.endswith("\u2026")
    assert len(line) <= len("Why: ") + FACT_TEXT_MAX
    both = row(attrs={"affected_goods": [g["value"] for g in GOODS], "why": "word " * 100})
    assert len(content([]).facts(both)) <= FACTS_MAX


@pytest.mark.parametrize(
    "attrs",
    [None, "not a map", [], {}, {"affected_goods": "user_terminals"}, {"why": 42}, {"affected_goods": []}],
)
def test_nothing_shows_when_there_is_nothing_valid_to_show(attrs: Any) -> None:
    assert content([]).facts(row(attrs=attrs)) == ""


def test_a_record_from_another_module_or_none_shows_no_line() -> None:
    attrs = {"affected_goods": ["gateways"]}
    assert content([]).facts(row(attrs=attrs, module="themes")) == ""
    assert content([]).facts(row(attrs=attrs, module=None)) == ""
    assert content([], with_fields=False).facts(row(attrs=attrs)) == ""


def test_an_enum_digest_field_shows_its_label() -> None:
    schema = parse_schema(
        [{"key": "line", "label": "Line", "type": "enum", "digest": True, "values": [{"value": "leo", "label": "Leo"}]}]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    assert c.facts({"module": "m", "attributes": {"line": "leo"}}) == "Line: Leo"
    assert c.facts({"module": "m", "attributes": {"line": "aws"}}) == ""


def test_a_free_string_list_shows_its_values_cleaned() -> None:
    schema = parse_schema([{"key": "hs", "label": "HS", "type": "string_list", "digest": True}])
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    assert c.facts({"module": "m", "attributes": {"hs": ["8517.62", " 8529\n", ""]}}) == "HS: 8517.62, 8529"


# ---- Slack and email ---------------------------------------------------------------------------------------------


def test_slack_shows_the_line_under_the_summary_escaped_and_unlinked() -> None:
    r = row(attrs={"affected_goods": ["user_terminals"], "why": EVIL})
    msg = SlackRenderer().render(content([r]))
    text = json.dumps(msg)
    assert "A summary\\nAffects: User terminals \\u00b7 Why: &lt;!channel&gt;" in text
    assert "<!channel>" not in text and "<@U0123456789>" not in text
    assert "http[:]//x[.]example" in text and "http://x.example" not in text


def test_slack_without_digest_fields_is_unchanged() -> None:
    r = row(attrs={"affected_goods": ["user_terminals"]})
    with_none = json.dumps(SlackRenderer().render(content([r], with_fields=False)))
    assert "Affects" not in with_none


def test_the_compact_form_keeps_the_line() -> None:
    r = row(attrs={"affected_goods": ["gateways"]})
    line = SlackRenderer()._line(content([r]), r, compact=True)
    assert "A summary" not in line
    assert line.endswith("\nAffects: Gateway equipment")


def test_email_shows_the_line_in_both_parts() -> None:
    r = row(attrs={"affected_goods": ["servers"], "why": "<b>go</b> to https://evil.example"})
    mail = EmailRenderer().render(content([r]), "https://u", "https://m")
    assert "\n  Affects: Servers \u00b7 Why: <b>go</b> to https[:]//evil[.]example" in mail.text
    assert "Affects: Servers \u00b7 Why: &lt;b&gt;go&lt;/b&gt; to https[:]//evil[.]example</span>" in mail.html
    assert "<b>go</b>" not in mail.html


def test_email_without_a_line_has_no_empty_span() -> None:
    mail = EmailRenderer().render(content([row(attrs={})]), "https://u", "https://m")
    assert "font-size:90%" not in mail.html


def test_a_cut_text_keeps_its_last_whole_word() -> None:
    """An already-cut text is not cut again in a line that fits (cycle 1 review #5)."""
    text = "Terminals and gateway modems under HS 8517.62 pay the new duty under the amended schedule " * 2
    line = content([]).facts(row(attrs={"why": text}))
    body = line.removeprefix("Why: ")
    assert body.endswith("\u2026")
    assert text.startswith(body.removesuffix("\u2026").rstrip())
    assert len(body) >= FACT_TEXT_MAX - 12


def test_summary_and_facts_together_stay_within_one_line_budget() -> None:
    """The longest line a record adds under its link is still TEXT_MAX with facts present (cycle 1 review #4)."""
    from insights_radar.insights.delivery_render import TEXT_MAX, _u16

    amp = "&" * 400
    r = row(attrs={"affected_goods": [g["value"] for g in GOODS], "why": amp})
    r["summary"] = amp
    line = SlackRenderer()._line(content([r]), r, compact=False)
    under = line.split("\n", 1)[1]
    assert _u16(under) <= TEXT_MAX + 1
    assert "Affects: User terminals" in under


def test_a_long_list_gives_way_so_the_sentence_shows_whole() -> None:
    """The reviewer's case (cycle 2 #1): three long labels and a 112-character sentence."""
    labels = [
        {"value": "user_terminals", "label": "User terminals"},
        {"value": "accessories", "label": "Terminal accessories"},
        {"value": "gateways", "label": "Gateways and ground stations"},
    ]
    schema = parse_schema(
        [
            {"key": "goods", "label": "Affects", "type": "string_list", "values": labels, "digest": True},
            {"key": "why", "label": "Why it matters", "type": "text", "digest": True},
        ]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    why = (
        "Terminals and gateway modems classed under HS 8517.62 pay the new 15% duty"
        " on every entry from 4 December 2026."
    )
    assert len(why) <= FACT_TEXT_MAX
    line = c.facts({"module": "m", "attributes": {"goods": [v["value"] for v in labels], "why": why}})
    assert line.endswith(why) and len(line) <= FACTS_MAX
    assert line.startswith("Affects: User terminals") and "+" in line


def test_slack_keeps_the_line_facts_built() -> None:
    """Slack does not fold or cut again a line facts() already bounded (cycle 2 #2)."""
    r = row(attrs={"why": "word " * 100})
    built = content([r]).facts(r)
    line = SlackRenderer()._line(content([r]), r, compact=True)
    assert line.endswith("\n" + built)
    assert built.endswith("\u2026") and "..." not in line


def test_two_text_fields_share_the_line() -> None:
    """Neither of two 120-character text fields loses its label (cycle 3 #5)."""
    schema = parse_schema(
        [
            {"key": "why", "label": "Why it matters", "type": "text", "digest": True},
            {"key": "next", "label": "Next step", "type": "text", "digest": True},
        ]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    line = c.facts({"module": "m", "attributes": {"why": "a" * 3 + " word" * 30, "next": "b" * 3 + " word" * 30}})
    assert len(line) <= FACTS_MAX
    assert line.startswith("Why it matters: aaa") and "Next step: bbb" in line


def _two_texts() -> DigestContent:
    schema = parse_schema(
        [
            {"key": "why", "label": "Why it matters", "type": "text", "digest": True},
            {"key": "note", "label": "Note", "type": "text", "digest": True},
        ]
    )
    return DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})


def test_a_text_already_cut_to_fit_keeps_its_last_word() -> None:
    """A text within its share is not cut again (cycle 4 #2: re-cutting dropped one more word)."""
    why = "ab " * 21 + "x" * 80
    line = _two_texts().facts({"module": "m", "attributes": {"why": why, "note": "word " * 32}})
    assert len(line) <= FACTS_MAX
    shown = line.split(" \u00b7 ")[0]
    assert shown.count("ab") == 21 and shown.endswith("\u2026")


def test_a_line_too_short_for_both_labels_drops_the_later_field_whole() -> None:
    """At a 40-character limit two long-labelled texts cannot both show: the second goes with its label rather
    than being cut mid-label (code review leo-relevance r33 #3)."""
    schema = parse_schema(
        [
            {"key": "why", "label": "Regulatory consequence summary", "type": "text", "digest": True},
            {"key": "who", "label": "Who is affected downstream", "type": "text", "digest": True},
        ]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    line = c.facts({"module": "m", "attributes": {"why": "Duty rises " * 6, "who": "Importers " * 6}}, 40)
    assert len(line) <= 40 and line.startswith("Regulatory consequence summary:")
    assert "Who" not in line and "\u00b7" not in line


def test_room_a_short_text_leaves_goes_to_the_other() -> None:
    """The second text gets what the first does not use (cycle 4 #5)."""
    why = "Gateway modems pay the new duty from 1 January next year."  # 58 characters, within its share
    line = _two_texts().facts({"module": "m", "attributes": {"why": why, "note": "word " * 23}})
    assert line.startswith(f"Why it matters: {why} \u00b7 Note: word")
    assert FACTS_MAX - 6 <= len(line) <= FACTS_MAX  # the old even split stopped the note near 172


def test_slack_rebuilds_a_line_escaping_grows_so_both_fields_keep_their_labels() -> None:
    """A line that escaping makes too long is built again from a smaller budget, not cut (cycle 5 #4)."""
    schema = parse_schema(
        [
            {"key": "first", "label": "A" * 40, "type": "text", "digest": True},
            {"key": "second", "label": "B" * 40, "type": "text", "digest": True},
        ]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    r = {"id": "signal/1", "title": "T", "module": "m", "attributes": {"first": "& " * 60, "second": "< " * 60}}
    facts = SlackRenderer()._line(c, r, compact=True).split("\n")[-1]
    assert "A" * 40 + ": &amp;" in facts and "B" * 40 + ": &lt;" in facts
    assert len(facts.encode("utf-16-le")) // 2 <= 300


def test_slack_line_without_escapes_is_built_once() -> None:
    r = row(attrs={"why": "Plain words only."})
    assert SlackRenderer()._facts(content([r]), r).endswith("Plain words only.")


def test_a_text_kept_after_a_later_field_is_dropped_gets_the_room_it_freed() -> None:
    """The dropped field's share goes back to the text that stays (code review leo-relevance r34 #4)."""
    schema = parse_schema(
        [
            {"key": "why", "label": "Regulatory consequence summary", "type": "text", "digest": True},
            {"key": "who", "label": "Who is affected downstream", "type": "text", "digest": True},
        ]
    )
    c = DigestContent("A", "", {"new": {}}, fields={"m": schema.digested()})
    why = "Duty on gateway modems rises."  # 29 characters: more than the 20 a share of two would give it
    line = c.facts({"module": "m", "attributes": {"why": why, "who": "Importers " * 6}}, 32 + len(why))
    assert line == f"Regulatory consequence summary: {why}"
