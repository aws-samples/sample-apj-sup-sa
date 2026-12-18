# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The 1.0 import's writes keep the query shape Neptune runs.

On Neptune, a node MERGE placed behind ``OPTIONAL MATCH ... WITH ... WHERE`` created nothing and answered
``c = 0`` without an error, so a whole 1.0 graph imported as empty (10 Dec 2026). The local Neo4j the
integration tests use runs that shape correctly, so only a check on the query text catches it. The filters
now run as reads of their own, and these tests pin what they decide.
"""

from __future__ import annotations

import re
from typing import Any

from insights_radar.graph.legacy import ImportReport, LegacyGraphImport

NODE = "fact/0190a000-0000-7000-8000-000000000003"
ORG = "organization/0190a000-0000-7000-8000-000000000001"
OTHER = "fact/0190a000-0000-7000-8000-000000000005"


class _Table:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    def scan(self, **kw: Any) -> dict[str, Any]:
        kinds = set(kw["FilterExpression"].get_expression()["values"][1])
        return {"Items": [i for i in self.items if i.get("kind") in kinds]}


class _Recorder:
    """Answers the import's reads from sets; ``gone_later`` and ``held_later`` appear after the first write."""

    def __init__(
        self,
        gone: set[str] | None = None,
        held: set[str] | None = None,
        present: set[str] | None = None,
        gone_later: set[str] | None = None,
        held_later: set[str] | None = None,
        later_on: str = "MERGE",
        unchecked: set[str] | None = None,
        kept_late: bool = False,
    ) -> None:
        self.queries: list[tuple[str, dict[str, Any]]] = []
        self.gone = set(gone or ())
        self.held = set(held or ())
        self.present = present  # None: every node asked about is there
        self._gone_later = set(gone_later or ())
        self._held_later = set(held_later or ())
        self._later_on = later_on
        # Made by an earlier run that failed before its check.
        self.unchecked = set(unchecked or ())
        # ``gone_later`` marks: from a delete that ran before the MERGE (it brought the node back), or, with
        # ``kept_late``, from delete_if_unlinked marking a node that was there and keeping it.
        self._kept_late = kept_late

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        p = params or {}
        self.queries.append((query, p))
        if self._later_on in query:
            self.gone |= self._gone_later
            self.held |= self._held_later
        if "MERGE (n:V:Node" in query:  # created: not there, or deleted just before the MERGE
            for r in p["rows"]:
                there = self.present is None or r["id"] in self.present
                if not there or (f"GONE#{r['id']}" in self._gone_later and not self._kept_late):
                    self.unchecked.add(r["id"])
        if "MERGE (n:V:Node" in query:
            assert "n._unchecked = r.cid" in query  # a token per creation (security review 90f3a6e #4)
        if "REMOVE n._unchecked" in query:
            # Each REMOVE names the token it read (code review 87eface #2, security review 90f3a6e #4).
            assert "n._unchecked = r.tok" in query
            assert all(r["tok"] == f"T#{r['id']}" for r in p["rows"])
            self.unchecked -= {r["id"] for r in p["rows"]}
        if "AS tok" in query:
            return [{"id": i, "tok": f"T#{i}"} for i in p["ids"] if i in self.unchecked]
        if "AS gone" in query:
            return [{"gone": [i for i in p["ids"] if i in self.gone]}]
        if "AS have" in query:
            have = [i for i in p["ids"] if self.present is None or i in self.present]
            return [{"have": have, "held": [i for i in have if i in self.held]}]
        if "AS kept" in query:  # no name clashes
            return []
        if "count(*) AS c" in query:
            return [{"c": len(p.get("rows", []))}]
        return [{"ids": []}]


def _node(node_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "pk": f"N#{node_id}",
        "sk": "META",
        "kind": "node",
        "id": node_id,
        "type": node_id.split("/", 1)[0],
        "title": "A title",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        **extra,
    }


def _key(node_id: str) -> dict[str, Any]:
    return {"pk": "K#organization#acme", "sk": "KEY", "kind": "key", "node_id": node_id}


def _edge(target: str) -> dict[str, Any]:
    return {
        "pk": f"N#{ORG}",
        "sk": f"E#supports#{target}",
        "kind": "edge",
        "edge_type": "supports",
        "source": ORG,
        "target": target,
        "created_at": "2026-01-01T00:00:00Z",
    }


def _rows(rec: _Recorder, marker: str) -> list[dict[str, Any]]:
    return [r for q, p in rec.queries if marker in q for r in p.get("rows", [])]


def _assert_no_filter_before_merge(rec: _Recorder) -> None:
    merges = [q for q, _ in rec.queries if "MERGE" in q]
    assert merges
    for query in merges:
        assert not re.search(r"OPTIONAL MATCH|WHERE|WITH", query.split("MERGE", 1)[0]), query


def test_no_write_of_either_pass_has_a_filter_in_front_of_its_merge() -> None:
    rec = _Recorder(present=set())
    imp = LegacyGraphImport(_Table([_node(NODE), _node(ORG), _key(ORG), _edge(NODE)]), rec)
    imp.nodes(ImportReport())
    imp.edges(ImportReport())
    _assert_no_filter_before_merge(rec)
    assert _rows(rec, "MERGE (k:V:NameKey") and _rows(rec, "MERGE (a)-[")


def test_a_node_deleted_in_2_0_is_left_out_with_its_key() -> None:
    rec = _Recorder(gone={f"GONE#{ORG}"}, present=set())
    report = LegacyGraphImport(_Table([_node(NODE), _node(ORG), _key(ORG)]), rec).nodes(ImportReport())
    assert [r["id"] for r in _rows(rec, "MERGE (n:V:Node")] == [NODE]
    assert report.nodes == 1
    assert not _rows(rec, "MERGE (k:V:NameKey") and report.keys == 0


def test_a_key_stays_when_its_delete_failed_and_the_node_is_still_there() -> None:
    rec = _Recorder(gone={f"GONE#{ORG}"}, present={ORG})
    report = LegacyGraphImport(_Table([_key(ORG)]), rec).nodes(ImportReport())
    assert [r["node"] for r in _rows(rec, "MERGE (k:V:NameKey")] == [ORG]
    assert report.keys == 1


def test_a_node_deleted_while_its_page_merges_goes_again() -> None:
    rec = _Recorder(present=set(), gone_later={f"GONE#{NODE}"})
    report = LegacyGraphImport(_Table([_node(NODE), _node(ORG)]), rec).nodes(ImportReport())
    assert [r["id"] for r in _rows(rec, "DETACH DELETE n")] == [NODE]
    assert any("op: 'delete'" in q for q, _ in rec.queries)
    assert report.nodes == 1


def test_a_node_there_before_a_rerun_and_deleted_during_it_stays_deleted() -> None:
    # The MERGE may have recreated it after the delete (security review e799d3c #1).
    rec = _Recorder(present={NODE}, gone_later={f"GONE#{NODE}"})
    LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert [r["id"] for r in _rows(rec, "DETACH DELETE n")] == [NODE]


def test_a_node_whose_delete_failed_before_the_pass_is_left_alone() -> None:
    rec = _Recorder(gone={f"GONE#{NODE}"}, present={NODE})
    LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert not _rows(rec, "DETACH DELETE n") and not _rows(rec, "MERGE (n:V:Node")


def test_the_key_of_a_node_deleted_while_keys_merge_goes_too() -> None:
    rec = _Recorder(present=set(), gone_later={f"GONE#{ORG}"}, later_on="MERGE (k:V:NameKey")
    LegacyGraphImport(_Table([_key(ORG)]), rec).nodes(ImportReport())
    assert [r["node"] for r in _rows(rec, "DELETE k")] == [ORG]
    # Nor is it checked for a clash: its node is gone (review dc25980 #2).
    assert not [p for q, p in rec.queries if "AS kept" in q]


def test_a_key_whose_node_survived_a_late_mark_stays() -> None:
    rec = _Recorder(present={ORG}, gone_later={f"GONE#{ORG}"}, later_on="MERGE (k:V:NameKey")
    LegacyGraphImport(_Table([_key(ORG)]), rec).nodes(ImportReport())
    assert not _rows(rec, "DELETE k")


def test_a_flagged_1_0_node_is_queued_even_with_a_mark() -> None:
    class _Ops:
        def __init__(self) -> None:
            self.queued: list[str] = []

    rec = _Recorder(gone={f"GONE#{NODE}"}, present={NODE})
    imp = LegacyGraphImport(_Table([_node(NODE, deleting=True)]), rec, ops_table=_Ops())
    asked: list[list[str]] = []
    imp._queue_deletes = asked.append  # type: ignore[method-assign]
    imp.nodes(ImportReport())
    assert asked == [[NODE]]


def test_the_edge_merge_skips_held_ends_and_counts_them() -> None:
    rec = _Recorder(held={NODE})
    report = LegacyGraphImport(_Table([_edge(NODE), _edge(OTHER)]), rec).edges(ImportReport())
    assert [r["t"] for r in _rows(rec, "MERGE (a)-[")] == [OTHER]
    assert report.edges == 1
    assert any(s.startswith("1 supports edges to nodes being deleted") for s in report.skipped)


def test_an_end_flagged_while_the_batch_merges_loses_its_new_link() -> None:
    rec = _Recorder(held_later={OTHER})
    report = LegacyGraphImport(_Table([_edge(NODE), _edge(OTHER)]), rec).edges(ImportReport())
    assert [r["t"] for r in _rows(rec, "DELETE e")] == [OTHER]
    assert report.edges == 1
    assert any(s.startswith("1 supports edges to nodes being deleted") for s in report.skipped)


def test_an_edge_with_a_missing_end_counts_as_missing_only() -> None:
    rec = _Recorder(held={ORG}, present={ORG})
    report = LegacyGraphImport(_Table([_edge(NODE)]), rec).edges(ImportReport())
    assert any(s.startswith("1 supports edges to missing nodes") for s in report.skipped)
    assert not any("being deleted" in s for s in report.skipped)


def test_a_node_made_by_a_page_that_failed_before_its_check_is_checked_on_the_rerun() -> None:
    # The delete mark is there now, so the node is left out of the MERGE, but its flag says the import made it
    # (security review 1d6b7b9 #1).
    rec = _Recorder(gone={f"GONE#{NODE}"}, present={NODE}, unchecked={NODE})
    LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert [r["id"] for r in _rows(rec, "DETACH DELETE n")] == [NODE]
    assert not _rows(rec, "MERGE (n:V:Node")


def test_a_node_already_there_and_marked_during_the_merge_is_left_alone() -> None:
    # Such as one delete_if_unlinked marked and kept: the import did not create it (code review 1d6b7b9 #2).
    rec = _Recorder(present={NODE}, gone_later={f"GONE#{NODE}"}, kept_late=True)
    LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert not _rows(rec, "DETACH DELETE n")


def test_a_rerun_that_removes_a_node_counted_before_goes_below_zero() -> None:
    # The pass's TOTAL adds this run's difference, so it ends right (code review 6fefba4 #3).
    rec = _Recorder(gone={f"GONE#{NODE}"}, present={NODE}, unchecked={NODE})
    report = LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert report.nodes == -1


def test_a_checked_node_loses_its_flag() -> None:
    rec = _Recorder(present=set())
    LegacyGraphImport(_Table([_node(NODE)]), rec).nodes(ImportReport())
    assert [r["id"] for r in _rows(rec, "REMOVE n._unchecked")] == [NODE]
    assert not rec.unchecked


def test_a_kept_key_whose_node_is_deleted_during_the_key_merge_goes() -> None:
    # The node's earlier delete failed, so its mark was there and its key kept; a second delete runs now
    # (code review 1d6b7b9 #3).
    rec = _Recorder(gone={f"GONE#{ORG}"}, present={ORG}, later_on="MERGE (k:V:NameKey")
    imp = LegacyGraphImport(_Table([_key(ORG)]), rec)
    real = rec.run

    def run(query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "MERGE (k:V:NameKey" in query:
            rec.present = set()
        return real(query, params)

    rec.run = run  # type: ignore[method-assign]
    imp.nodes(ImportReport())
    assert [r["node"] for r in _rows(rec, "DELETE k")] == [ORG]


_WRITE = re.compile(r"\b(MERGE|CREATE|DELETE|SET|REMOVE)\b", re.I)
# The ``WHERE x IS NULL`` filter on an OPTIONAL MATCH is the shape Neptune ran as a no-op. The
# ``count(..) AS held WHERE held = 0`` gates are not: the live end-to-end cleanup deletes through one.
# Any ``IS NULL`` in the WHERE that follows the WITH counts, in any case, on a variable or a property.
_GATED = re.compile(
    r"OPTIONAL\s+MATCH\b.*?\bWITH\b(?:(?!\bWHERE\b).)*\bWHERE\b"
    r"(?:(?!\b(?:WITH|MATCH|RETURN|SET|MERGE|CREATE|DELETE|REMOVE)\b).)*?\bIS\s+NULL\b",
    re.I | re.S,
)
# The two queries Neptune ran as no-ops (10 Dec node pass; the orphaned-draft flag before a1896bf0).
_KNOWN_BAD = (
    "UNWIND $rows AS r OPTIONAL MATCH (g:V:Gone {`~id`: r.gid}) WITH r, g WHERE g IS NULL "
    "MERGE (n:V:Node {`~id`: r.id}) RETURN count(n) AS c",
    "UNWIND $rows AS r MATCH (:V:Gone {`~id`: 'GONE#' + r.s}) OPTIONAL MATCH (a:V:Node {`~id`: r.s}) "
    "WITH r, a WHERE a IS NULL MATCH (b:V:Node {`~id`: r.t}) WHERE b.merge_into IS NULL "
    "SET b.deleting = true RETURN collect(r.t) AS ids",
)


def _gated(query: str) -> bool:
    return bool((m := _GATED.search(query)) and _WRITE.search(query[m.end() :]))


def _text(node: Any, names: dict[str, str]) -> str:
    """A query argument as one string: f-string pieces and ``+`` joins put back together, module-level string
    constants (``_DEG``) filled in, and any other expression left as a placeholder."""
    import ast

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(v, names) for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text(node.left, names) + _text(node.right, names)
    if isinstance(node, ast.Name) and node.id in names:
        return names[node.id]
    return " x "


def _queries(module: Any) -> list[str]:
    """Every query the module sends: the first argument of each ``run`` / ``_run`` call."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(module))
    names = {
        t.id: n.value.value
        for n in tree.body
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    return [
        _text(n.args[0], names)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"run", "_run", "_batched"}
        and n.args
    ]


def test_the_shape_check_catches_the_known_no_ops_and_their_variants() -> None:
    assert all(_gated(q) for q in _KNOWN_BAD)
    for q in (
        "OPTIONAL MATCH (a {`~id`: $i}) WITH r, a WHERE r.k = 1 AND a IS NULL SET r.x = 1",
        "OPTIONAL MATCH (a) WITH a WHERE (a IS NULL) MERGE (b)",
        "optional  match (a) with a where a.id is null create (b)",
    ):
        assert _gated(q), q
    assert not _gated("OPTIONAL MATCH (d) WITH n, count(d) AS held WHERE held = 0 SET n.deleting = true")
    assert not _gated("OPTIONAL MATCH (a) WITH a WHERE a IS NULL RETURN count(*) AS c")


def test_no_write_in_the_graph_code_sits_behind_a_gated_optional_match() -> None:
    """The shape Neptune ran as a no-op: a write after ``OPTIONAL MATCH ... WITH ... WHERE x IS NULL`` in one query."""
    import importlib
    import pkgutil

    import insights_radar.graph as graph

    mods = [importlib.import_module(f"{graph.__name__}.{m.name}") for m in pkgutil.iter_modules(graph.__path__)]
    queries = [q for mod in mods for q in _queries(mod)]
    assert len(queries) > 60  # the scan sees the graph code's queries (77 on 11 Dec), not none
    assert [q for q in queries if _gated(q)] == []


class _Marks:
    """``clear_gone``'s reads and batches: ``pending_after`` batches in, an import becomes pending."""

    def __init__(self, marks: int, pending_after: int | None = None) -> None:
        self.marks = marks
        self.batches = 0
        self.pending_after = pending_after
        self.queries: list[str] = []

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.queries.append(query)
        if "ImportMark" in query:
            pending = self.pending_after is not None and self.batches >= self.pending_after
            return [{"ok": 1}] if pending else []
        self.batches += 1
        c = min(self.marks, 1000)
        self.marks -= c
        return [{"c": c}]


def test_clear_gone_loops_until_no_mark_is_left() -> None:
    from insights_radar.graph.legacy import clear_gone

    marks = _Marks(2500)
    clear_gone(marks)
    assert (marks.marks, marks.batches) == (0, 4)  # 1000, 1000, 500, then 0
    assert all("OPTIONAL MATCH" not in q for q in marks.queries)


def test_clear_gone_stops_once_an_import_is_pending() -> None:
    from insights_radar.graph.legacy import clear_gone

    marks = _Marks(2500, pending_after=1)
    clear_gone(marks)
    assert (marks.marks, marks.batches) == (1500, 1)
