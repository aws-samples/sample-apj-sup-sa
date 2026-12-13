# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The one-time import of a 1.0 deployment's graph table into Neptune.

Release 1.0 kept the graph in a DynamoDB table (adjacency list: ``N#<id>``/``META`` nodes,
``N#<from>``/``E#<type>#<to>`` edges, ``K#<type>#<name_key>``/``KEY`` entity name keys). The table is
retained when the stack moves to Neptune, and the seed step reads it into the graph in two passes:
nodes and name keys first, then the edges, which need both ends. Every write is a ``MERGE`` on the
vertex or edge id, so a pass that is run again (after a timeout, by the Seed run again) adds nothing
twice, and a node or name key the new release already wrote is left as it is.

Not imported: create idempotency keys (they lapse within ``DEDUPE_DAYS``), output listing items
(the node's ``created_at`` replaces them), and merge claims (a merge that stopped in 1.0 is run again
by its administrator, so its duplicate comes across live, without the ``deleting`` flag the claim set).
A node a 1.0 delete had flagged keeps its ``deleting`` flag, so the next sweep finishes the delete.
Each imported node gets a ``GraphChange``, so the indexer fills the search index.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr

from insights_radar.core.clock import Clock, SystemClock, iso
from insights_radar.core.dynamo import PageHook
from insights_radar.core.ids import IdGenerator
from insights_radar.graph.cypher import CypherClient
from insights_radar.graph.registry import EdgeType, NodeType

BATCH = 100  # rows per query: one Neptune transaction each
PAGE = 1000  # items per scan page; the seed records its place after each
_CORE = ("id", "type", "title", "summary", "description", "created_by", "created_at", "updated_at", "version")
_OPTIONAL = ("evidence_url", "published_at", "confidence", "insight_kind", "module")


# How often one page's new nodes are checked before the page is left to the next run.
CHECKS = 5
_NONE = object()


def plain(value: Any) -> Any:
    """A DynamoDB value as plain Python: Decimals become int or float."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list | set):
        return [plain(v) for v in value]
    return value


def node_props(item: dict[str, Any]) -> dict[str, Any]:
    """A 1.0 node item's vertex properties, in the form ``GraphRepository`` writes them."""
    raw = plain(item)
    p: dict[str, Any] = {k: raw[k] for k in _CORE if k in raw}
    p.setdefault("summary", "")
    p.setdefault("description", "")
    p.setdefault("created_by", "")
    p["version"] = int(p.get("version", 1))
    if raw.get("attributes"):
        p["attributes"] = json.dumps(raw["attributes"], sort_keys=True)
    if raw.get("aliases"):
        p["aliases"] = json.dumps(list(raw["aliases"]))
    if "private" in raw:  # absent on a node written before the stamp existed (SR2-01): kept absent
        p["private"] = bool(raw["private"])
    if raw.get("fetched"):
        p["fetched"] = True
    for key in _OPTIONAL:
        if raw.get(key) is not None:
            p[key] = raw[key]
    # 1.0 flagged a merge's duplicate ``deleting`` together with its ``merge_claim``. The claim is not
    # imported, so neither is that flag: the entity stays live and its administrator runs the merge again.
    # Kept, the flag would make every merge refuse it (code review 64c647c #3).
    if raw.get("deleting") and not raw.get("merge_claim"):
        p["deleting"] = True
    return p


def _known_type(item: dict[str, Any]) -> bool:
    """Whether a 1.0 node's type is one this release has and its id names that type: any other vertex would
    make every read that includes it fail (code review 0ce1412 #2)."""
    node_type = str(item.get("type", ""))
    if node_type not in {t.value for t in NodeType}:
        return False
    return str(item.get("id", "")).split("/", maxsplit=1)[0] == node_type


def edge_props(item: dict[str, Any]) -> dict[str, Any]:
    raw = plain(item)
    p: dict[str, Any] = {
        "source": raw["source"],
        "target": raw["target"],
        "edge_type": raw["edge_type"],
        "created_by": raw.get("created_by", ""),
        "created_at": raw.get("created_at", ""),
    }
    if raw.get("confidence") is not None:
        p["confidence"] = raw["confidence"]
    if raw.get("run_id"):
        p["run_id"] = raw["run_id"]
    return p


log = logging.getLogger(__name__)


@dataclass
class ImportReport:
    nodes: int = 0
    keys: int = 0
    edges: int = 0
    skipped: list[str] = field(default_factory=list)  # items that could not be imported, by key

    def to_public(self) -> dict[str, Any]:
        return {"nodes": self.nodes, "keys": self.keys, "edges": self.edges, "skipped": self.skipped[:50]}


def clear_gone(cypher: CypherClient) -> None:
    """Delete every delete mark, a bounded batch at a time (code review 3704886 #6, 1529b0d #7), and only while
    no import is pending: each batch checks again, so an import that starts meanwhile keeps the marks written
    after the next check (code review a9dac6f #7). The check is its own query, so the delete does not depend on
    an ``OPTIONAL MATCH ... WITH ... WHERE`` gate on Neptune, where one such gate (``WHERE g IS NULL``) made the
    import's MERGE a no-op. A mark written between a check and its batch can be lost if an import becomes
    pending in that gap (two Seed runs can overlap). That costs nothing: ``pending`` only turns on for a first
    import or a stale reset, when the graph holds no imported node a 2.0 delete could mark."""
    while not cypher.run("MATCH (m:V:ImportMark) WHERE m.pending = true RETURN 1 AS ok LIMIT 1", {}):
        rows = cypher.run("MATCH (g:V:Gone) WITH g LIMIT 1000 DELETE g RETURN count(*) AS c", {})
        if not rows or not rows[0]["c"]:
            return


class LegacyGraphImport:
    """Reads the retained 1.0 graph table (a boto3 ``Table``) into the graph."""

    def __init__(
        self,
        table: Any,
        cypher: CypherClient,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        ops_table: Any | None = None,
    ) -> None:
        self._table = table
        self._cypher = cypher
        self._clock = clock or SystemClock()
        self._ids = ids or IdGenerator(self._clock)
        self._ops = ops_table

    def graph_marked(self, table_name: str) -> bool:
        """Whether this graph holds the marker of an import from ``table_name``."""
        rows = self._cypher.run("MATCH (m:V:ImportMark {`~id`: $id}) RETURN 1 AS ok", {"id": f"IMPORT#{table_name}"})
        return bool(rows)

    def mark_graph(self, table_name: str) -> None:
        self._cypher.run(
            "MERGE (m:V:ImportMark {`~id`: $id}) SET m.table = $t, m.at = $now, m.pending = true",
            {"id": f"IMPORT#{table_name}", "t": table_name, "now": iso(self._clock.now())},
        )

    def mark_finished(self, table_name: str) -> None:
        """Drop the import marker's ``pending`` flag once both passes are done: until then a merge would lose
        the 1.0 edges the edge pass has yet to bring in (code review cdba815 #2; ``GraphRepository.merge_entity``)."""
        self._cypher.run("MATCH (m:V:ImportMark {`~id`: $id}) REMOVE m.pending", {"id": f"IMPORT#{table_name}"})
        # The delete marks only matter while an import is unfinished (code review c71b334 #3).
        if not self._cypher.run("MATCH (m:V:ImportMark) WHERE m.pending = true RETURN 1 AS ok LIMIT 1", {}):
            clear_gone(self._cypher)

    def _queue_deletes(self, node_ids: list[str]) -> None:
        """Queue for the sweep the imported nodes a 1.0 delete flagged: the sweep may already have found them
        missing from the graph, before the import reached them, and dropped their queue items (code review
        ddb340c #1). Only nodes the graph holds flagged are queued, never a live node of the same id."""
        if self._ops is None or not node_ids:
            return
        rows = self._cypher.run(
            "UNWIND $ids AS i MATCH (n:V:Node {`~id`: i}) WHERE n.deleting = true "
            "RETURN i AS id, n.type AS type, n.title AS title",
            {"ids": node_ids},
        )
        for row in rows:
            with contextlib.suppress(self._ops.meta.client.exceptions.ConditionalCheckFailedException):
                self._ops.put_item(
                    Item={
                        "pk": DELETE_QUEUE_PK,
                        "sk": str(row["id"]),
                        "kind": "graph_delete",
                        "requested_by": "system:import",
                        "requested_at": iso(self._clock.now()),
                        "type": str(row.get("type") or ""),
                        "title": str(row.get("title") or "")[:200],
                    },
                    ConditionExpression="attribute_not_exists(pk)",
                )

    def _pages(
        self, kinds: tuple[str, ...], start: dict[str, Any] | None, on_page: PageHook | None
    ) -> Iterator[list[dict[str, Any]]]:
        kw: dict[str, Any] = {
            "FilterExpression": Attr("kind").is_in(list(kinds)),
            "ConsistentRead": True,
            "Limit": PAGE,
        }
        if start:
            kw["ExclusiveStartKey"] = start
        while True:
            page = self._table.scan(**kw)
            yield page.get("Items", [])
            last = page.get("LastEvaluatedKey")
            if on_page is not None and not on_page(last):
                return
            if not last:
                return
            kw["ExclusiveStartKey"] = last

    def nodes(
        self, report: ImportReport, start: dict[str, Any] | None = None, on_page: PageHook | None = None
    ) -> ImportReport:
        """Pass 1: nodes and entity name keys."""
        for items in self._pages(("node", "key"), start, on_page):
            nodes: list[dict[str, Any]] = []
            keys: list[dict[str, Any]] = []
            for item in items:
                pk = str(item.get("pk", ""))
                if item.get("kind") == "node" and pk.startswith("N#") and item.get("id") and _known_type(item):
                    nodes.append(
                        {
                            "id": str(item["id"]),
                            "gid": f"GONE#{item['id']}",
                            "p": node_props(item),
                            "cid": f"C#{self._ids.uuid7()}",
                        }
                    )
                elif item.get("kind") == "key" and pk.startswith("K#") and item.get("node_id"):
                    keys.append({"key": pk, "node": str(item["node_id"]), "gid": f"GONE#{item['node_id']}"})
                else:
                    report.skipped.append(pk)
            # A node deleted in 2.0 since this page was first read stays deleted (code review c71b334 #3). The
            # delete marks are read by a query of their own: on Neptune, a MERGE behind an OPTIONAL MATCH and
            # WITH ... WHERE created nothing and reported 0 rows, no error, so a whole 1.0 graph imported as
            # empty (seen on a live cluster, 10 Dec 2026). Local Neo4j ran the combined query correctly.
            gone = self._gone([str(n["gid"]) for n in nodes])
            live = [n for n in nodes if n["gid"] not in gone]
            # Each node the MERGE creates carries ``_unchecked`` until the check below has run, so the check
            # covers a node made by an earlier run of this page that failed before its check (security review
            # 1d6b7b9 #1). ``_node`` maps named fields only, so it never reaches a reader. The flag holds a token
            # for this creation (the upsert's change id), and every write below names it, so nothing aimed at an
            # earlier copy of the node can stamp or clear a copy made since (code review 87eface #1, #2).
            report.nodes += self._batched(
                "UNWIND $rows AS r MERGE (n:V:Node {`~id`: r.id}) "
                "ON CREATE SET n += r.p, n._new = true, n._unchecked = r.cid "
                "WITH n, r WHERE n._new = true REMOVE n._new "
                "CREATE (:V:GraphChange {`~id`: r.cid, cid: r.cid, node_id: r.id, op: 'upsert', at: $now}) "
                "RETURN count(*) AS c",
                [{k: v for k, v in n.items() if k != "gid"} for n in live],
            )
            # A delete writes its mark before it deletes, so a node this import created that has a mark may have
            # been deleted and brought back by the MERGE (code review 672c0d4 #2, security review e799d3c #1). It
            # goes again. Only nodes the import created are checked: a node that was there before is left as it
            # is (code review 1d6b7b9 #2). ``delete_if_unlinked`` never touches a node with ``_unchecked``, so a
            # mark on one always comes from a delete (code review 6fefba4 #1, 6cbfefc #1; no times: security
            # review 6724bf4 #1).
            # Checked again until no copy is left that this run has not read: another run's MERGE can make a
            # copy after this run read the page, and if that run dies before its check, nothing else visits
            # the page once this run moves the cursor on (security review c47a32f6 #1). A page whose copies
            # keep changing raises, so the cursor stays before it and the next run checks it again.
            seen: dict[str, Any] = {}
            for _ in range(CHECKS):
                unchecked = {
                    i: t for i, t in self._unchecked([str(n["id"]) for n in nodes]).items() if seen.get(i, _NONE) != t
                }
                if not unchecked:
                    break
                seen.update(unchecked)
                marked = self._gone([f"GONE#{i}" for i in unchecked])
                back = {i for i in unchecked if f"GONE#{i}" in marked}
                # Not capped at this run's count: a node an earlier, failed run made and counted can go here, and
                # the pass's TOTAL adds this run's difference (code review 6fefba4 #3).
                # The flag is checked again in the delete itself: two Seed runs can overlap, and the other one may
                # have checked this node since (security review aa54c2e #1). A node a ``delete()`` has stamped
                # (``_del``) is that delete's to decide, not the import's: it deletes the node itself or, failing,
                # leaves it in use, even when it died before its cleanup ran. A copy the MERGE made after a delete has
                # no stamp, so it still goes (security review 7470fd9 #1). Any marked, unstamped, unchecked copy goes,
                # whatever its token: one another run made since this one read it is a delete brought back too
                # (security review 90f3a6e #1). The token gates only the two REMOVE passes below.
                report.nodes -= self._batched(
                    "UNWIND $rows AS r MATCH (n:V:Node {`~id`: r.id}) "
                    "WHERE n._unchecked IS NOT NULL AND n._del IS NULL "
                    "DETACH DELETE n "
                    "CREATE (:V:GraphChange {`~id`: r.cid, cid: r.cid, node_id: r.id, op: 'delete', at: $now}) "
                    "RETURN count(*) AS c",
                    [{"id": i, "cid": f"C#{self._ids.uuid7()}"} for i in sorted(back)],
                )
                # A delete that starts after this check deletes the node itself; the flag can go, with any stamp a
                # failed delete left (code review 7470fd9 #2). A marked node left above for its stamp is checked too.
                self._batched(
                    "UNWIND $rows AS r MATCH (n:V:Node {`~id`: r.id}) WHERE n._unchecked = r.tok "
                    "REMOVE n._unchecked, n._del RETURN count(*) AS c",
                    [{"id": i, "tok": unchecked[i]} for i in sorted(unchecked) if i not in back],
                )
                self._batched(
                    "UNWIND $rows AS r MATCH (n:V:Node {`~id`: r.id}) "
                    "WHERE n._unchecked = r.tok AND n._del IS NOT NULL "
                    "REMOVE n._unchecked, n._del RETURN count(*) AS c",
                    [{"id": i, "tok": unchecked[i]} for i in sorted(back)],
                )
            else:
                raise RuntimeError(f"1.0 import: nodes still unchecked after {CHECKS} checks; the page runs again")
            # From every node of the page, as before: _queue_deletes keeps only those the graph holds flagged.
            self._queue_deletes([str(n["id"]) for n in nodes if n["p"].get("deleting")])
            # A key is skipped only when its node was deleted: a mark left by a delete that failed keeps the key
            # (code review 83214ad #2). Filtered here, not in the MERGE query, like the nodes above (672c0d4 #1).
            key_gone = self._gone([str(k["gid"]) for k in keys])
            key_nodes = self._present([str(k["node"]) for k in keys])
            keys = [k for k in keys if k["gid"] not in key_gone or k["node"] in key_nodes]
            report.keys += self._batched(
                "UNWIND $rows AS r MERGE (k:V:NameKey {`~id`: r.key}) "
                "ON CREATE SET k.key = r.key, k.node_id = r.node, k._new = true "
                "WITH k WHERE k._new = true REMOVE k._new RETURN count(*) AS c",
                [{"key": k["key"], "node": k["node"]} for k in keys],
            )
            # A node deleted while its key was merged: its key goes too, so the name is free again (security
            # review e799d3c #2). Only a key still naming that node, as delete() does. Every key is checked again,
            # including one kept above for a node whose earlier delete failed: a second delete can run now
            # (code review 1d6b7b9 #3); ``still`` keeps it while its node is there.
            late = self._gone([str(k["gid"]) for k in keys])
            if late:
                still = self._present([str(k["node"]) for k in keys if k["gid"] in late])
                self._batched(
                    "UNWIND $rows AS r MATCH (k:V:NameKey {`~id`: r.key}) WHERE k.node_id = r.node DELETE k "
                    "RETURN count(*) AS c",
                    [{"key": k["key"], "node": k["node"]} for k in keys if k["gid"] in late and k["node"] not in still],
                )
                keys = [k for k in keys if k["gid"] not in late or k["node"] in still]
            # A name the 2.0 app gave another entity while the import was unfinished keeps that entity: the
            # 1.0 one comes in without its name key, so it is reported for an operator to merge rather than
            # left as a silent duplicate (code review 16ba76e #2). A key of a deleted node is not a clash
            # (code review 83214ad #6): those were dropped from ``keys`` above.
            for clash in self._key_clashes(keys):
                log.warning("1.0 import: %s", clash)
                report.skipped.append(clash)
        return report

    def _gone(self, gids: list[str]) -> set[str]:
        """Which of these delete marks the graph holds."""
        if not gids:
            return set()
        out = self._cypher.run(
            "UNWIND $ids AS i MATCH (:V:Gone {`~id`: i}) RETURN collect(i) AS gone", {"ids": sorted(set(gids))}
        )
        return set(out[0]["gone"]) if out else set()

    def _unchecked(self, ids: list[str]) -> dict[str, Any]:
        """Which of these nodes the import created and has not yet checked for a delete, each with the token of
        its creation (code review 87eface #1)."""
        if not ids:
            return {}
        out = self._cypher.run(
            "UNWIND $ids AS i MATCH (n:V:Node {`~id`: i}) WHERE n._unchecked IS NOT NULL "
            "RETURN i AS id, n._unchecked AS tok",
            {"ids": sorted(set(ids))},
        )
        # One row per node, no map literal: plain shapes only on Neptune (security review 90f3a6e #3).
        return {str(r["id"]): r["tok"] for r in out}

    def _present(self, ids: list[str]) -> set[str]:
        """Which of these nodes the graph holds."""
        if not ids:
            return set()
        out = self._cypher.run(
            "UNWIND $ids AS i MATCH (:V:Node {`~id`: i}) RETURN collect(i) AS have", {"ids": sorted(set(ids))}
        )
        return set(out[0]["have"]) if out else set()

    def _key_clashes(self, keys: list[dict[str, Any]]) -> list[str]:
        clashes: list[str] = []
        for i in range(0, len(keys), BATCH):
            rows = self._cypher.run(
                "UNWIND $rows AS r MATCH (k:V:NameKey {`~id`: r.key}) WHERE k.node_id <> r.node "
                "RETURN r.key AS key, k.node_id AS kept, r.node AS legacy",
                {"rows": keys[i : i + BATCH]},
            )
            clashes += [f"{r['key']} names {r['kept']}, not 1.0 node {r['legacy']}: merge them" for r in rows]
        return clashes

    def edges(
        self, report: ImportReport, start: dict[str, Any] | None = None, on_page: PageHook | None = None
    ) -> ImportReport:
        """Pass 2: the edges, once every node is in. An edge to a node that is gone is skipped."""
        for items in self._pages(("edge",), start, on_page):
            by_type: dict[EdgeType, list[dict[str, Any]]] = {}
            for item in items:
                try:
                    edge = EdgeType(item["edge_type"])
                    p = edge_props(item)
                except (KeyError, ValueError):
                    report.skipped.append(f"{item.get('pk', '')}|{item.get('sk', '')}")
                    continue
                eid = f"E#{p['source']}#{edge.value}#{p['target']}"
                by_type.setdefault(edge, []).append({"s": p["source"], "t": p["target"], "eid": eid, "p": p})
            for edge, rows in by_type.items():
                # No link to a node being deleted, as link() refuses one: the delete read its links once (code
                # review 3704886 #2). A merge's duplicate is linked, as before: the merge's rerun moves its edges
                # (code review 1529b0d #3). The ends are read first and filtered here, not in the MERGE query:
                # see the node pass for what Neptune did with a filtered MERGE.
                have, held = self._ends(rows)
                live = [r for r in rows if r["s"] not in held and r["t"] not in held]
                # The relationship type comes from the enum, never from the table's text.
                made = self._batched(
                    "UNWIND $rows AS r MATCH (a:V:Node {`~id`: r.s}), (b:V:Node {`~id`: r.t}) "
                    f"MERGE (a)-[e:`{edge.value}` {{`~id`: r.eid}}]->(b) ON CREATE SET e += r.p, e._new = true "
                    # Only the edges this pass created count: a resumed pass re-reads edges it already made
                    # (code review 3286fc3 #7).
                    "WITH e WHERE e._new = true REMOVE e._new RETURN count(*) AS c",
                    live,
                )
                # An end flagged for deletion while the batch was merged: the delete read its links before this
                # one was made, so the link goes now and counts as held (code review 672c0d4 #3).
                _, held_now = self._ends(live)
                late = [r for r in live if r["s"] in held_now or r["t"] in held_now]
                made -= min(
                    made,
                    self._batched(
                        f"UNWIND $rows AS r MATCH (:V:Node {{`~id`: r.s}})-[e:`{edge.value}` {{`~id`: r.eid}}]->"
                        "(:V:Node {`~id`: r.t}) DELETE e RETURN count(*) AS c",
                        late,
                    ),
                )
                held |= held_now
                report.edges += made
                missing = sum(1 for r in rows if r["s"] not in have or r["t"] not in have)
                if missing:
                    report.skipped.append(f"{missing} {edge.value} edges to missing nodes (page from {rows[0]['eid']})")
                if edge is EdgeType.HAS_DRAFT:
                    self._drafts_go_with_their_idea(rows)
                # Both ends present, one being deleted; an edge with a missing end counts as missing only (code
                # review 1529b0d #6).
                n_held = sum(1 for r in rows if {r["s"], r["t"]} <= have and (r["s"] in held or r["t"] in held))
                if n_held:
                    report.skipped.append(
                        f"{n_held} {edge.value} edges to nodes being deleted (page from {rows[0]['eid']})"
                    )
        return report

    def _drafts_go_with_their_idea(self, rows: list[dict[str, Any]]) -> None:
        """A 1.0 draft of an idea being deleted is not linked to it (code review 3704886 #2): it is flagged and
        queued instead, so it goes with its idea rather than being left behind without one."""
        if self._ops is None:  # nothing to queue it on: it is not flagged either (code review 1529b0d #5)
            return
        # Every such draft each time, already flagged or not: a run stopped between the flag and the queue write
        # queues it on the next (code review 1529b0d #2).
        flagged = self._cypher.run(
            "UNWIND $rows AS r MATCH (a:V:Node {`~id`: r.s}), (b:V:Node {`~id`: r.t}) "
            # Not a draft held by a merge: the merge's rerun owns it (code review a9dac6f #3).
            "WHERE a.deleting = true AND a.merge_into IS NULL AND b.merge_into IS NULL "
            "SET b.deleting = true RETURN collect(r.t) AS ids",
            {"rows": rows},
        )
        # An idea already deleted during the import leaves only its delete mark: its draft goes the same way, as
        # remove() found no link to it (code review 0158793 #1). A mark on an idea still there changes nothing.
        # Reads first, then a plain write: Neptune ran a write behind ``OPTIONAL MATCH ... WHERE a IS NULL`` as a
        # no-op (the 10 Dec node pass), and this query had that shape.
        # The mark ids are built here, as everywhere else, not in Cypher.
        marks = self._gone([f"GONE#{r['s']}" for r in rows])
        gone = {r["s"] for r in rows if f"GONE#{r['s']}" in marks}
        gone -= self._present(sorted(gone))
        orphaned: list[dict[str, Any]] = []
        if drafts := sorted({r["t"] for r in rows if r["s"] in gone}):
            orphaned = self._cypher.run(
                "UNWIND $ids AS t MATCH (b:V:Node {`~id`: t}) WHERE b.merge_into IS NULL "
                "SET b.deleting = true RETURN collect(t) AS ids",
                {"ids": drafts},
            )
        ids = [*(flagged[0]["ids"] if flagged else []), *(orphaned[0]["ids"] if orphaned else [])]
        self._queue_deletes([str(i) for i in ids])

    def _ends(self, rows: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
        """The ends of these edges the graph has, and those of them being deleted (not a merge's duplicate)."""
        ids = sorted({r["s"] for r in rows} | {r["t"] for r in rows})
        out = self._cypher.run(
            "UNWIND $ids AS i MATCH (n:V:Node {`~id`: i}) "
            "RETURN collect(i) AS have, "
            "[x IN collect(CASE WHEN n.deleting = true AND n.merge_into IS NULL THEN i END) WHERE x IS NOT NULL] "
            "AS held",
            {"ids": ids},
        )
        have = set(out[0]["have"]) if out else set()
        held = set(out[0]["held"]) if out else set()
        return have, held

    def now(self) -> Any:
        return self._clock.now()

    def _batched(self, query: str, rows: list[dict[str, Any]]) -> int:
        done = 0
        for i in range(0, len(rows), BATCH):
            out = self._cypher.run(query, {"rows": rows[i : i + BATCH], "now": iso(self._clock.now())})
            done += int(out[0]["c"]) if out else 0
        return done


# The sweep's delete queue (``moderation.QUEUE_PK``; not imported, to keep this module free of the app's).
DELETE_QUEUE_PK = "GRAPHDELETE"
# Distinct problems an import pass keeps across Seed runs (an item holds at most 400 KB).
SKIPPED_KEPT = 1000


def _ledger_name(name: str, table_name: str) -> str:
    """The pass's cursor, per legacy table: another table must not resume from this one's place."""
    return f"import_graph_{name}:{table_name}:v1"


def _add_totals(ops_table: Any, mark: dict[str, str], report: ImportReport, before: tuple[int, ...]) -> Any:
    """Add what this run of a pass did to the pass's TOTAL item, and return the item.

    The counts span every Seed run that worked on the pass: the done mark of an import that took several
    deploys counted only the last one's rows (code review 72418f2 #5). A page a resumed run reads again
    reports its problems again, so they are kept as a set (code review ddb340c #5)."""
    total_key = {**mark, "sk": "TOTAL"}
    seen = set(ops_table.get_item(Key=total_key, ConsistentRead=True).get("Item", {}).get("skipped", set()))
    fresh = [e for e in dict.fromkeys(report.skipped[before[3] :]) if e not in seen]
    update = "ADD nodes :n, #k :k, edges :e, skipped_count :s, runs :one"
    sets = ["v = :v"]
    values: dict[str, Any] = {
        ":v": IMPORT_VERSION,
        ":n": report.nodes - before[0],
        ":k": report.keys - before[1],
        ":e": report.edges - before[2],
        ":one": 1,
    }
    room = max(SKIPPED_KEPT - len(seen), 0)
    kept = fresh[:room]
    # Counted only when kept, so a page read again cannot count it twice; more than fit is flagged instead
    # (code review 3704886 #7).
    values[":s"] = len(kept)
    if kept:
        update += ", skipped :set"
        values[":set"] = set(kept)
    if len(fresh) > len(kept):
        sets.append("skipped_more = :t")
        values[":t"] = True
    return ops_table.update_item(
        Key=total_key,
        UpdateExpression=f"{update} SET {', '.join(sets)}",
        ExpressionAttributeNames={"#k": "keys"},
        ExpressionAttributeValues=values,
        ReturnValues="ALL_NEW",
    )["Attributes"]


# Longer than the Seed can run (Lambda's 900 s maximum), so a live run never loses its lease to another.
LEASE_SECONDS = 960


class _Lease:
    """The ops-table item that lets one Seed run at a time import the 1.0 graph."""

    def __init__(self, ops_table: Any, table_name: str, legacy: LegacyGraphImport) -> None:
        self._t = ops_table
        self._key = {"pk": f"MIGRATION#import_graph_lease:{table_name}", "sk": "LEASE"}
        self._legacy = legacy
        self._owner = f"L#{legacy._ids.uuid7()}"

    def _now(self) -> int:
        return int(self._legacy.now().timestamp())

    def _failed(self) -> type[Exception]:
        failed: type[Exception] = self._t.meta.client.exceptions.ConditionalCheckFailedException
        return failed

    def take(self) -> bool:
        now = self._now()
        try:
            self._t.put_item(
                Item={**self._key, "kind": "migration", "owner": self._owner, "expires": now + LEASE_SECONDS},
                ConditionExpression="attribute_not_exists(pk) OR expires < :now",
                ExpressionAttributeValues={":now": now},
            )
        except self._failed():
            return False
        return True

    def renew(self) -> bool:
        """False when another run has taken the lease since: this run then stops after the page it is on."""
        try:
            self._t.update_item(
                Key=self._key,
                UpdateExpression="SET expires = :exp",
                ConditionExpression="#o = :me",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":exp": self._now() + LEASE_SECONDS, ":me": self._owner},
            )
        except self._failed():
            log.warning("1.0 import: the import lease was taken by another Seed run; stopping")
            return False
        return True

    def release(self) -> None:
        try:
            self._t.delete_item(
                Key=self._key,
                ConditionExpression="#o = :me",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":me": self._owner},
            )
        except self._failed():
            pass  # another run holds it now
        except Exception:
            log.exception("1.0 import: could not release the import lease; it expires by itself")


# Done and TOTAL marks carry the version of the import that wrote them. The import whose node MERGE sat behind
# OPTIONAL MATCH ... WITH ... WHERE ran on Neptune without creating anything or raising, and wrote no version.
# Its finished nodes pass (no version, 0 nodes) and an unfinished one (a TOTAL with no version: the pages before
# its cursor may have been read by that query) are not trusted. Importing again when the 1.0 table really was
# empty, or a pass the fixed query had started, costs one more scan.
IMPORT_VERSION = 2


def _stale_marks(ops_table: Any, table_name: str) -> bool:
    base = f"MIGRATION#import_graph_nodes:{table_name}"
    done = ops_table.get_item(Key={"pk": base, "sk": "DONE"}, ConsistentRead=True).get("Item")
    if done:
        # Every mark the no-op builds wrote has ``runs``. Marks written before 057bf8ce count only their last
        # run and have none, so "0 nodes" there can be a real import (code review 72c9a8a5 #1). A 0-node mark
        # from a working build after 057bf8ce is imported again once, at the cost of one scan.
        return "v" not in done and "runs" in done and int(done.get("nodes", 0)) == 0
    # An unfinished pass still has its merge gate up and its delete marks, so starting it again is safe
    # (security review 72c9a8a5 #2).
    total = ops_table.get_item(Key={"pk": base, "sk": "TOTAL"}, ConsistentRead=True).get("Item")
    return bool(total) and "v" not in total


def run_import(
    ops_table: Any, ledger: Any, legacy: LegacyGraphImport, keep_going: Callable[[], bool], table_name: str
) -> dict[str, Any] | None:
    """Both passes through the seed's ``MigrationLedger``, so a pass that runs short of time resumes where it
    stopped when the Seed runs again (invoked by hand, or by a deploy that changes the Seed function). A
    finished pass leaves a done mark naming the table, so later Seed runs never scan it again. Returns the report, or
    None when the whole import was done before.

    The marks and cursors live in the retained ops table, so they are trusted only while the graph carries
    the import's own marker: a cluster an update rolled back and made again, or any graph without the marker,
    starts the import from the beginning rather than skipping it (code review ddb340c #2)."""
    report = ImportReport()
    out: dict[str, Any] = {"finished": False}
    # One import at a time: two overlapping Seed runs could each read a page before a delete and MERGE a copy
    # after the other had checked it, and the shared cursor would leave that copy unchecked for good once the
    # marks are cleared (code and security review 15ed8a77). A run that finds the lease held does nothing and
    # says so; the lease outlives the longest Seed run, so one that died frees it once it expires.
    lease = _Lease(ops_table, table_name, legacy)
    if not lease.take():
        log.warning("1.0 import: another Seed run holds the import lease; this run imports nothing")
        return {**report.to_public(), **out, "busy": True}

    def held() -> bool:
        return keep_going() and lease.renew()

    try:
        return _import_passes(ops_table, ledger, legacy, held, table_name, report, out)
    finally:
        lease.release()


def _import_passes(
    ops_table: Any,
    ledger: Any,
    legacy: LegacyGraphImport,
    keep_going: Callable[[], bool],
    table_name: str,
    report: ImportReport,
    out: dict[str, Any],
) -> dict[str, Any] | None:
    stale = _stale_marks(ops_table, table_name)
    if stale:
        log.warning("1.0 import: marks from an import whose node MERGE Neptune ran as a no-op; importing again")
        # The merge gate goes up before anything is deleted: a run that dies partway through the reset leaves
        # it up, and the trigger (the nodes pass's DONE, else its TOTAL) is deleted last, so the next run
        # resets again (security review 72c9a8a5 #1).
        legacy.mark_graph(table_name)
    if stale or not legacy.graph_marked(table_name):
        for name in ("edges", "nodes"):
            base = f"MIGRATION#import_graph_{name}:{table_name}"
            ops_table.delete_item(Key={"pk": f"MIGRATION#{_ledger_name(name, table_name)}", "sk": "STATE"})
            for sk in ("TOTAL", "DONE"):
                ops_table.delete_item(Key={"pk": base, "sk": sk})
        legacy.mark_graph(table_name)
    for name, run in (("nodes", legacy.nodes), ("edges", legacy.edges)):
        mark = {"pk": f"MIGRATION#import_graph_{name}:{table_name}", "sk": "DONE"}
        done = ops_table.get_item(Key=mark, ConsistentRead=True).get("Item")
        if done:
            if done.get("skipped_more"):  # finished on an earlier run (code review 4d45f0b #6)
                out["skipped_more"] = True
            continue
        if not keep_going():
            return {**report.to_public(), **out}
        before = (report.nodes, report.keys, report.edges, len(report.skipped))
        failed = False
        try:
            ledger.run(_ledger_name(name, table_name), lambda s, h, run=run: run(report, s, h), keep_going)
        except BaseException:
            failed = True
            raise
        finally:
            # A page that raises (Neptune busy) leaves the pages before it recorded: their counts are added
            # here too, or the done mark of the run that finishes would miss them (code review e82ca5c #4).
            # Adding them must not replace that error with its own (code review 0ce1412 #3).
            try:
                totals = _add_totals(ops_table, mark, report, before)
            except Exception:
                if not failed:
                    raise
                log.exception("1.0 import: could not add the %s pass's totals; its own error follows", name)
        if ledger.cursor(_ledger_name(name, table_name)) is not None:
            return {**report.to_public(), **out}
        counted = {k: int(totals[k]) for k in ("nodes", "keys", "edges", "skipped_count", "runs")}
        ops_table.put_item(
            Item={
                **mark,
                "kind": "migration",
                "v": IMPORT_VERSION,
                "at": iso(legacy.now()),
                **counted,
                "skipped": sorted(totals.get("skipped", set()))[:50],
                # More problems than were kept: the count is a floor (code review a9dac6f #2).
                "skipped_more": bool(totals.get("skipped_more")),
            }
        )
        out["ran"] = True
        if totals.get("skipped_more"):
            out["skipped_more"] = True
    # Both passes are done (now or on an earlier deploy): merges may run.
    legacy.mark_finished(table_name)
    if not out.pop("ran", False):
        return None
    return {**report.to_public(), "finished": True, **({"skipped_more": True} if out.get("skipped_more") else {})}
