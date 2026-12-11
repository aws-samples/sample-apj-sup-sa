# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The knowledge graph on Amazon Neptune (openCypher), the internal radar's system of record.

Every vertex the graph writes carries the label ``V`` and a user-defined id (`` `~id` ``):

| vertex | labels | `~id` |
|---|---|---|
| node | ``V:Node`` | the node id, ``<type>/<uuid7>`` |
| entity name key | ``V:NameKey`` | ``K#<type>#<name_key>`` |
| create idempotency key (kept ``DEDUPE_DAYS``) | ``V:Dedupe`` | ``D#<key>`` |
| change for the search index (the outbox) | ``V:GraphChange`` | ``C#<uuid7>`` |

An edge is a relationship typed by its ``EdgeType`` (from the enum, never from user text) with id
``E#<from>#<type>#<to>``. A second CREATE of a taken id fails, which is how two agents racing to
create "Acme Motors" end up with one node, and how re-adding an edge is a no-op. One query is one
transaction, so a node and its name key, or an edge and the check that both ends exist and are not
being deleted, commit together. Degrees are counted from the graph when a node is read, never
stored. Updates use an optimistic ``version``.

Each change to a node also writes a ``GraphChange`` in the same query; the indexer drains them
into the search index every minute (the internal radar's sync-os outbox).
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from insights_radar.core.clock import Clock, SystemClock, iso
from insights_radar.core.dynamo import PageHook
from insights_radar.core.errors import ConflictError, NotFoundError, ValidationError
from insights_radar.core.ids import IdGenerator
from insights_radar.core.names import NameNormalizer
from insights_radar.graph.cypher import CypherClient, DuplicateId
from insights_radar.graph.legacy import clear_gone
from insights_radar.graph.model import ALIASES_MAX, DESCRIPTION_MAX, Edge, Node, NodeFactory, node_type_of
from insights_radar.graph.registry import ENTITIES, Category, EdgeType, NodeType, Registry

log = logging.getLogger(__name__)

MAX_PAGE = 100
MAX_BFS_DEPTH = 3
MAX_EDGES_PER_HOP = 200
# How many sequential graph round trips one applied merge may make inside the API's 29 s: two per link moved (the
# write, and a read when the kept entity already has that edge), three per description rewritten (a read, and the
# update's own read and write), and the fixed steps around them. Counting links alone let 190 links and 150
# rewrites, about 640 round trips, pass the limit (code review 9129496 #2); counting one per link undercounted a
# true duplicate, whose links the kept entity mostly has already (code review 2e69df0 #2).
# The fixed steps are about 24 (reads of both entities and their flags, the hold check, the import gate, the claim,
# the private stamp, the text and name merges, the key moves and the delete), and each of the two plan passes reads
# its neighbours a hundred at a time (code review a5b165c #4).
MERGE_WRITES_MAX = 300
MERGE_FIXED_TRIPS = 24


def _link_to(node_id: str) -> re.Pattern[str]:
    """A description link to ``node_id`` itself: the id must end where the link does, so a longer id that begins
    with it does not match (code review 6de11ef #5). Ids are ``<type>/<uuid7>``, so only a letter, digit or ``-``
    continues one; a ``.`` ending a sentence does not (code review 0eb1ee0 #1)."""
    return re.compile(rf"/insights/nodes/{re.escape(node_id)}(?![A-Za-z0-9-])")


def _merge_round_trips(plan: dict[str, Any]) -> int:
    moved = int(plan["moved"])
    # The plan reads the ends of moved and dropped edges and the kept entity, 100 at a time (b6bd14f #2).
    chunks = -(-(moved + len(plan["dropped"]) + 1) // 100)
    # A rewrite at worst: read, update (read and write), flags read, read again, update (code review 02686e3 #3).
    return 2 * moved + 7 * len(plan["descriptions_rewritten"]) + MERGE_FIXED_TRIPS + 2 * chunks


def _merge_too_big(writes: int) -> ConflictError:
    return ConflictError(
        f"this merge needs {writes} graph round trips, more than one request can finish ({MERGE_WRITES_MAX}); "
        "unlink some of the duplicate's links first",
        {"writes": writes, "limit": MERGE_WRITES_MAX},
    )


DEDUPE_DAYS = 7  # how long a create's idempotency key is kept, so a runtime retry is a no-op
GET_MANY_CHUNK = 100
LIGHT_CHUNK = 500  # a read without the degree counts is cheap, so it takes more ids at a time

# Read a node with its degrees: the edges are counted, so no counter can drift.
_DEG = (
    " OPTIONAL MATCH (n)<-[_ri]-() WITH n, count(_ri) AS _i"
    " OPTIONAL MATCH (n)-[_ro]->() WITH n, _i, count(_ro) AS _o"
    " RETURN properties(n) AS n, _i AS i, _o AS o"
)
_NO_DEG = " RETURN properties(n) AS n, 0 AS i, 0 AS o"
_CHANGE = "CREATE (:V:GraphChange {`~id`: $cid, cid: $cid, node_id: $cnode, op: $cop, at: $now})"
# Fields a node vertex can carry, apart from the always-present core. Only these names are ever
# written into a query's text (REMOVE n.<field>), never a caller's.
_OPTIONAL = (
    "attributes",
    "aliases",
    "private",
    "fetched",
    "evidence_url",
    "published_at",
    "confidence",
    "insight_kind",
    "module",
    "name_key",
)
_FLAGS = ("deleting", "merge_into")


@dataclass(frozen=True, slots=True)
class Page:
    items: list[Node]
    cursor: str | None


@dataclass(frozen=True, slots=True)
class Neighborhood:
    nodes: list[Node]
    edges: list[Edge]
    truncated: bool
    # One-hop paging: how many distinct neighbours the caller may see (a hidden one is never counted, security
    # review r7) and where this page starts. None for a multi-hop walk.
    total: int | None = None
    offset: int = 0


def _encode_position(kind: str, sort: str, node_id: str) -> str:
    raw = json.dumps({"k": kind, "s": sort, "i": node_id}, sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_position(cursor: str | None, kind: str) -> tuple[str, str] | None:
    """A listing cursor back into its (sort value, id). A crafted cursor is a 400, never a query on
    another listing: it must name this listing and hold two strings."""
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (ValueError, json.JSONDecodeError, RecursionError) as err:
        raise ValidationError("cursor is invalid") from err
    if (
        not isinstance(data, dict)
        or set(data) != {"k", "s", "i"}
        or data["k"] != kind
        or not isinstance(data["s"], str)
        or not isinstance(data["i"], str)
    ):
        raise ValidationError("cursor is invalid")
    return data["s"], data["i"]


def _props(node: Node) -> dict[str, Any]:
    """A node's vertex properties. Neptune keeps no map or list values, so attributes and aliases are
    JSON text; an absent optional field is no property at all."""
    p: dict[str, Any] = {
        "id": node.id,
        "type": node.type.value,
        "title": node.title,
        "summary": node.summary,
        "description": node.description,
        "created_by": node.created_by,
        "created_at": node.created_at,
        "updated_at": node.updated_at,
        "version": node.version,
    }
    if node.attributes:
        p["attributes"] = json.dumps(node.attributes, sort_keys=True)
    if node.aliases:
        p["aliases"] = json.dumps(list(node.aliases))
    if node.private or node.stamped:
        # Absent only on a node written before the stamp existed: an update keeps it absent, so
        # rewriting an old node never declares it public (SR2-01).
        p["private"] = node.private
    if node.fetched:
        p["fetched"] = True
    for key in ("evidence_url", "published_at", "confidence", "insight_kind", "module"):
        value = getattr(node, key)
        if value is not None:
            p[key] = value
    if node.name_key:
        p["name_key"] = node.name_key
    return p


def _node(row: dict[str, Any]) -> Node:
    p = row["n"]
    return Node(
        id=p["id"],
        type=NodeType(p["type"]),
        title=p["title"],
        summary=p.get("summary", ""),
        description=p.get("description", ""),
        attributes=json.loads(p["attributes"]) if p.get("attributes") else {},
        aliases=tuple(json.loads(p["aliases"])) if p.get("aliases") else (),
        evidence_url=p.get("evidence_url"),
        published_at=p.get("published_at"),
        confidence=p.get("confidence"),
        insight_kind=p.get("insight_kind"),
        module=p.get("module"),
        private=bool(p.get("private", False)),
        stamped="private" in p,
        fetched=bool(p.get("fetched", False)),
        created_by=p.get("created_by", ""),
        created_at=p.get("created_at", ""),
        updated_at=p.get("updated_at", ""),
        version=int(p.get("version", 1)),
        in_degree=int(row.get("i") or 0),
        out_degree=int(row.get("o") or 0),
    )


def _edge(raw: dict[str, Any]) -> Edge:
    return Edge(
        source=raw["source"],
        type=EdgeType(raw["edge_type"]),
        target=raw["target"],
        created_by=raw.get("created_by", ""),
        created_at=raw.get("created_at", ""),
        confidence=raw.get("confidence"),
        run_id=raw.get("run_id"),
    )


def _edge_id(source_id: str, edge: EdgeType, target_id: str) -> str:
    return f"E#{source_id}#{edge.value}#{target_id}"


def _rel(edge: EdgeType | None) -> str:
    """The relationship pattern's type: from the enum only (a query's text never holds user input)."""
    return f":`{EdgeType(edge).value}`" if edge is not None else ""


class GraphRepository:
    def __init__(
        self,
        cypher: CypherClient,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        sleep: Callable[[float], None] = time.sleep,
        ddb: Any | None = None,
    ) -> None:
        """``ddb`` is a boto3 DynamoDB resource, for ``put_while_exists`` (a vote or a mark in the ops table)."""
        self._cypher = cypher
        self._clock = clock or SystemClock()
        self._ids = ids or IdGenerator(self._clock)
        self._sleep = sleep
        self._ddb = ddb

    # ---- queries -------------------------------------------------------------------

    @property
    def cypher(self) -> CypherClient:
        return self._cypher

    def _run(self, query: str, **params: Any) -> list[dict[str, Any]]:
        return self._cypher.run(query, params)

    def _change(self, node_id: str, op: str) -> dict[str, Any]:
        """The parameters ``_CHANGE`` needs: one outbox entry for the search index."""
        return {"cid": f"C#{self._ids.uuid7()}", "cnode": node_id, "cop": op, "now": iso(self._clock.now())}

    # ---- nodes ---------------------------------------------------------------------

    def new_id(self, node_type: NodeType) -> str:
        return f"{node_type.value}/{self._ids.uuid7()}"

    def _stamp(self, draft: Node, actor: str, node_id: str | None = None) -> Node:
        now = iso(self._clock.now())
        return NodeFactory.validate(
            replace(
                draft,
                id=node_id or draft.id or self.new_id(draft.type),
                created_by=actor,
                created_at=now,
                updated_at=now,
                version=1,
                stamped=True,
                in_degree=0,
                out_degree=0,
            )
        )

    def create(self, draft: Node, actor: str) -> Node:
        """Create a non-entity node (entities go through ``upsert_entity``)."""
        if draft.category is Category.ENTITY:
            raise ValidationError("use upsert_entity for entity nodes")
        node = self._stamp(draft, actor)
        try:
            self._run(
                f"CREATE (n:V:Node {{`~id`: $id}}) SET n += $p {_CHANGE}",
                id=node.id,
                p=_props(node),
                **self._change(node.id, "upsert"),
            )
        except DuplicateId as err:
            raise ConflictError("node already exists", {"id": node.id}) from err
        return node

    def create_once(self, draft: Node, actor: str, dedupe_key: str, retry: bool = True) -> tuple[Node, bool]:
        """Create a node, or return the one an earlier call with the same ``dedupe_key`` made.

        The module runtime retries a tool call that timed out with identical arguments, and every
        create used to make a second node: duplicate evidence with no way to tell the copies apart.
        The key expires after ``DEDUPE_DAYS``, so this is a retry window rather than a permanent
        uniqueness rule.
        """
        key = f"D#{dedupe_key}"
        node = replace(self._stamp(draft, actor), version=draft.version or 1)
        expires = iso(self._clock.now() + timedelta(days=DEDUPE_DAYS))
        try:
            self._run(
                "CREATE (n:V:Node {`~id`: $id}) SET n += $p "
                "CREATE (:V:Dedupe {`~id`: $key, node_id: $id, expires_at: $exp}) " + _CHANGE,
                id=node.id,
                p=_props(node),
                key=key,
                exp=expires,
                **self._change(node.id, "upsert"),
            )
            return node, True
        except DuplicateId as err:
            rows = self._run("MATCH (d:V:Dedupe {`~id`: $key}) RETURN d.node_id AS id, d.expires_at AS e", key=key)
            if not rows:
                # The node id collided rather than the key, which uuid7 makes vanishingly unlikely:
                # a retryable 409, never a silent second node.
                raise ConflictError("node is being created concurrently; retry") from err
            raced, expired = str(rows[0]["id"]), str(rows[0]["e"]) < iso(self._clock.now())
            if not expired:
                try:
                    found = self.get(raced)
                except NotFoundError:
                    if not retry:
                        raise
                else:
                    # A node flagged for deletion (a create whose links failed, queued for the sweep) is gone
                    # for this purpose: every link the retry asks for would be refused (code review 92b0ff4 #1).
                    if not self.is_deleting(raced):
                        return found, False
                    if not retry:
                        raise ConflictError("node is being created concurrently; retry") from err
            elif not retry:
                raise ConflictError("node is being created concurrently; retry") from err
        # The key outlived its node (a person deleted it, or a failed link cleaned it up) or its window:
        # it is no longer the record of a create, so it goes and the create is made afresh. Otherwise the
        # same evidence could not be recorded again for a week, and the retry a 409 asked for was a 404
        # (B3-056, B3-057).
        self._run("MATCH (d:V:Dedupe {`~id`: $key}) WHERE d.node_id = $id DELETE d", key=key, id=raced)
        return self.create_once(draft, actor, dedupe_key, retry=False)

    def expire_dedupes(self, limit: int = 500) -> int:
        """Delete idempotency keys past their window (the sweep calls this). Returns how many went."""
        rows = self._run(
            "MATCH (d:V:Dedupe) WHERE d.expires_at < $now WITH d LIMIT $lim DELETE d RETURN count(*) AS c",
            now=iso(self._clock.now()),
            lim=limit,
        )
        return int(rows[0]["c"]) if rows else 0

    def _key_owner(self, key: str) -> str | None:
        rows = self._run("MATCH (k:V:NameKey {`~id`: $k}) RETURN k.node_id AS id", k=key)
        return str(rows[0]["id"]) if rows else None

    def find_entity(self, node_type: NodeType, name: str) -> Node | None:
        owner = self._key_owner(f"K#{node_type.value}#{NameNormalizer.key(name)}")
        if owner is None:
            return None
        try:
            return self.get(owner)
        except NotFoundError:  # a name key can outlive its node: no match, not a failed search (r12)
            return None

    def find_first_entities(self, groups: Sequence[Sequence[tuple[NodeType, str]]]) -> list[Node]:
        """For each group of (type, spelling) candidates, the entity of the first spelling that names one,
        in two queries however many spellings: search's exact-name match made one Neptune round trip per
        type and spelling (code review 6652653 #3). A key that outlived its node is skipped."""
        keyed = [[f"K#{t.value}#{NameNormalizer.key(name)}" for t, name in group] for group in groups]
        wanted = list(dict.fromkeys(k for group in keyed for k in group))
        if not wanted:
            return []
        rows = self._run("MATCH (k:V:NameKey) WHERE k.key IN $keys RETURN k.key AS key, k.node_id AS id", keys=wanted)
        found = {str(r["key"]): str(r["id"]) for r in rows}
        nodes = self.get_many(list(dict.fromkeys(found.values())))
        result: list[Node] = []
        for group in keyed:
            hit = next((nodes[found[k]] for k in group if k in found and found[k] in nodes), None)
            if hit is not None:
                result.append(hit)
        return result

    def upsert_entity(self, draft: Node, actor: str) -> tuple[Node, bool]:
        """Create the entity, or return the existing one with the same normalised name.

        On a match, empty summary/description are filled and new aliases appended; nothing
        an earlier writer set is overwritten. Returns ``(node, created)``.
        """
        if draft.category is not Category.ENTITY:
            raise ValidationError("upsert_entity only accepts entity types")
        node = self._stamp(draft, actor, self.new_id(draft.type))
        key = f"K#{node.type.value}#{node.name_key}"
        variant = self._variant_entity(node)
        if variant is not None:  # the other spelling is kept as an alias, for keyword search
            return self._merge_into(self._live(variant), replace(node, aliases=(*node.aliases, node.title)), actor)
        try:
            self._run(
                "CREATE (n:V:Node {`~id`: $id}) SET n += $p "
                "CREATE (:V:NameKey {`~id`: $key, key: $key, node_id: $id}) " + _CHANGE,
                id=node.id,
                p=_props(node),
                key=key,
                **self._change(node.id, "upsert"),
            )
            return node, True
        except DuplicateId:
            pass
        existing = self.find_entity(node.type, node.title)
        if existing is None:
            # The name key outlived its node (a delete that failed part-way): this writer takes it back and
            # creates the entity, so the name is never lost for good (code review r56).
            if self._drop_stale_key(key):
                return self.upsert_entity(draft, actor)
            raise ConflictError("entity is being created concurrently; retry")
        return self._merge_into(self._live(existing), node, actor)

    def _live(self, entity: Node) -> Node:
        """The entity an upsert matched, or the one it is being merged into. One being deleted is refused: every
        link to it would fail until the sweep has removed it (code review 4c23187 #2)."""
        flags = self._flags(entity.id) or {}
        into = flags.get("merge_into")
        if into:
            into = str(into)
            if self._release_orphaned(entity.id, into):
                # The kept entity is gone, so the merge can never finish: the duplicate is free again, rather than
                # refused for good (code review 8265409 #1).
                return self.get(entity.id)
            if self._names_moved(entity, into):  # past the point a merge rolls back (code review 8265409 #3)
                return self.get(into)
            raise ConflictError("this entity is being merged; retry", {"id": entity.id})
        if flags.get("deleting"):
            raise ConflictError("this entity is being deleted; retry once it is gone", {"id": entity.id})
        return entity

    def _drop_stale_key(self, key: str) -> bool:
        """Delete a name key whose node is gone, only while it still names that node. False when its node
        exists after all (another writer is creating it right now)."""
        stale = self._key_owner(key)
        if stale is None:
            return True  # gone already: the retry creates it
        if self._flags(stale) is not None:
            return False
        rows = self._run(
            "MATCH (k:V:NameKey {`~id`: $k}) WHERE k.node_id = $id DELETE k RETURN count(*) AS c", k=key, id=stale
        )
        return bool(rows and int(rows[0]["c"]))

    def _variant_entity(self, node: Node) -> Node | None:
        """An existing entity this one is another name for (CTR HC-118, QA-082, HCB-043), found both ways:
        the name with or without a trailing "(alias)", a trailing kind word (SDK, framework, library,
        toolkit) or a leading vendor word (AWS, Amazon), and, for a product or a topic, the same name
        under the other of the two ("Platform Engineering" was forked across both). A company and its
        same-named product are legitimately two nodes, so organizations are left alone. One query
        looks every spelling up; the preferred order is the exact type first, then the spelling order of
        ``_name_variants``."""
        types = [node.type]
        if node.type in _PRODUCT_OR_TOPIC:
            types += [t for t in _PRODUCT_OR_TOPIC if t is not node.type]
        names = _name_variants(node.title, node.type)
        wanted: list[str] = []
        for node_type in types:
            for name in names if node_type is node.type else [node.title, *names]:
                wanted.append(f"K#{node_type.value}#{NameNormalizer.key(name)}")
        wanted = list(dict.fromkeys(wanted))
        rows = self._run("MATCH (k:V:NameKey) WHERE k.key IN $keys RETURN k.key AS key, k.node_id AS id", keys=wanted)
        found = {str(r["key"]): str(r["id"]) for r in rows}
        # A key can outlive its node (deleted, or a create that failed half way): it is skipped.
        nodes = self.get_many(found.values())
        return next((nodes[found[k]] for k in wanted if k in found and found[k] in nodes), None)

    def _merge_into(self, existing: Node, node: Node, actor: str) -> tuple[Node, bool]:
        if actor.startswith("module:") and existing.created_by != actor:
            # Another writer's entity (a person's, or another module's): a module may link to it but not
            # rewrite its text, aliases (which steer keyword ranking) or attributes.
            return existing, False
        # Past the alias cap, extra aliases are dropped rather than failing: one noisy writer must not lock
        # the entity against every later upsert.
        merged_aliases = tuple(dict.fromkeys([*existing.aliases, *node.aliases]))[:ALIASES_MAX]
        changes: dict[str, Any] = {}
        if not existing.summary and node.summary:
            changes["summary"] = node.summary
        if not existing.description and node.description:
            changes["description"] = node.description
        if merged_aliases != existing.aliases:
            changes["aliases"] = list(merged_aliases)
        if node.attributes:
            extra = {k: v for k, v in node.attributes.items() if k not in existing.attributes}
            if extra:
                changes["attributes"] = {**existing.attributes, **extra}
        if not changes:
            return existing, False
        if node.private:
            # Filled from private material: the entity is private from now on (B3-003).
            changes["private"] = True
        return self.update(existing.id, changes, existing.version, actor), False

    def get(self, node_id: str) -> Node:
        node_type_of(node_id)
        rows = self._run("MATCH (n:V:Node {`~id`: $id})" + _DEG, id=node_id)
        if not rows:
            raise NotFoundError(f"node {node_id} not found", {"id": node_id})
        return _node(rows[0])

    def get_many(self, node_ids: Iterable[str], *, degrees: bool = True) -> dict[str, Node]:
        """The nodes by id. ``degrees=False`` skips counting each node's edges (they read as 0), for a caller
        that only needs the node's own fields (code review 4447855 #2)."""
        ids = list(dict.fromkeys(node_ids))
        out: dict[str, Node] = {}
        size, tail = (GET_MANY_CHUNK, _DEG) if degrees else (LIGHT_CHUNK, _NO_DEG)
        for start in range(0, len(ids), size):
            chunk = ids[start : start + size]
            for row in self._run("MATCH (n:V:Node) WHERE n.id IN $ids" + tail, ids=chunk):
                node = _node(row)
                out[node.id] = node
        return out

    def _flags(self, node_id: str) -> dict[str, Any] | None:
        """The node's delete and merge flags, or None if it is gone."""
        rows = self._run(
            "MATCH (n:V:Node {`~id`: $id}) RETURN n.deleting AS deleting, n.merge_into AS merge_into", id=node_id
        )
        if not rows:
            return None
        return {k: v for k, v in rows[0].items() if v is not None}

    UPDATABLE = frozenset(
        {
            "title",
            "summary",
            "description",
            "attributes",
            "aliases",
            "evidence_url",
            "published_at",
            "confidence",
            "private",
        }
    )

    def update(self, node_id: str, changes: dict[str, Any], expected_version: int, actor: str) -> Node:
        unknown = set(changes) - self.UPDATABLE
        if unknown:
            raise ValidationError(f"fields cannot be updated: {', '.join(sorted(unknown))}")
        current = self.get(node_id)
        if current.version != expected_version:
            raise ConflictError(
                "node was changed by someone else; reload and retry",
                {"expected": expected_version, "actual": current.version},
            )
        if (
            "title" in changes
            and current.category is Category.ENTITY
            and NameNormalizer.key(str(changes["title"])) != current.name_key
        ):
            raise ValidationError("entity titles cannot be renamed to a different name; add an alias instead")
        if "aliases" in changes:
            changes = {**changes, "aliases": tuple(changes["aliases"] or ())}
        # ``private`` only ever rises: a writer that read private material stamps the node private, and
        # nothing lowers it again. Asked for False it is no change at all, so a node written before the
        # stamp existed stays unstamped rather than being declared public (SR2-01, B3-001).
        raise_private = changes.get("private") is True
        changes = {k: v for k, v in changes.items() if k != "private"}
        if raise_private:
            changes = {**changes, "private": True, "stamped": True}
        # A change that only moves whitespace is stored but does not move updated_at, the "changed
        # since" clock listings and the modules' cursors use: a no-op edit cannot refloat an old output (B2-108).
        material = any(
            self._material(getattr(current, k), v) for k, v in changes.items() if k not in ("private", "stamped")
        )
        now = iso(self._clock.now()) if material else current.updated_at
        updated = NodeFactory.validate(replace(current, **changes, updated_at=now, version=current.version + 1))
        del actor  # recorded in the audit log by the caller
        props = _props(updated)
        cleared = [k for k in _OPTIONAL if k in _props(current) and k not in props]
        remove = (" REMOVE " + ", ".join(f"n.{k}" for k in cleared)) if cleared else ""
        # Only a change to what the search document holds goes to the outbox: a confidence, attributes or
        # whitespace edit costs no embedding (CTR HC-058, code review 1af13d3 #1).
        searchable = self.indexed_view(updated) != self.indexed_view(current)
        rows = self._run(
            f"MATCH (n:V:Node {{`~id`: $id}}) WHERE n.version = $v SET n += $p{remove}"
            f"{' ' + _CHANGE if searchable else ''} RETURN n.id AS id",
            id=node_id,
            v=expected_version,
            p=props,
            **(self._change(node_id, "upsert") if searchable else {}),
        )
        if not rows:
            raise ConflictError("node was changed by someone else; reload and retry")
        return updated

    # The node fields a search document is built from (``OutboxIndexer.document``), timestamps aside: search
    # reloads every hit from the graph, so the index's own dates are never read.
    INDEXED_FIELDS = (
        "type",
        "title",
        "aliases",
        "summary",
        "description",
        "search_text",
        "private",
        "created_by",
        "insight_kind",
        "module",
    )

    @classmethod
    def indexed_view(cls, node: Node) -> tuple[Any, ...]:
        """What the node's search document depends on; text up to whitespace, as ``_material`` compares it."""
        return tuple(" ".join(v.split()) if isinstance(v := getattr(node, f), str) else v for f in cls.INDEXED_FIELDS)

    @staticmethod
    def _material(before: Any, after: Any) -> bool:
        """Whether ``after`` differs from ``before`` in more than whitespace."""
        if isinstance(before, str) and isinstance(after, str):
            return before.split() != after.split()
        return bool(before != after)

    # DynamoDB-era migrations (the list index and name keys of the adjacency-list table). The graph
    # needs neither: kept so an older seed's ledger entry finishes at once.
    def rekey_list_index(
        self, page_size: int = 500, start: dict[str, Any] | None = None, on_page: PageHook | None = None
    ) -> int:
        del page_size, start
        if on_page is not None:
            on_page(None)
        return 0

    def rekey_names(
        self, page_size: int = 500, start: dict[str, Any] | None = None, on_page: PageHook | None = None
    ) -> tuple[int, int]:
        del page_size, start
        if on_page is not None:
            on_page(None)
        return 0, 0

    def index_created(
        self, page_size: int = 500, start: dict[str, Any] | None = None, on_page: PageHook | None = None
    ) -> int:
        del page_size, start
        if on_page is not None:
            on_page(None)
        return 0

    # ---- delete and merge -----------------------------------------------------------

    def _mark_gone(self, node_id: str) -> bool:
        """While a 1.0 import is unfinished, a node deleted here leaves a mark, written before the delete, so a
        rerun of the import's node pass does not bring it back (code review c71b334 #3). The marks go when the
        import finishes. The pending mark is read by a query of its own: on Neptune, a MERGE behind
        ``MATCH ... WHERE ... WITH`` can create nothing without an error (the 1.0 import, 10 Dec 2026). A node the
        import made that has a mark is deleted by the import; ``delete_if_unlinked`` never touches such a node and
        a failed ``delete`` marks the node checked, so a mark on an unchecked node means a delete, unless the
        failed delete could not even do that (code review 6cbfefc #1, aa54c2e #1, 8a84470 #1-#2; security review
        aa54c2e #2). A checked node can keep a mark that ``delete_if_unlinked`` or a failed ``delete`` wrote; the
        import leaves checked nodes alone. Marks are never taken back: one ``GONE#id`` serves every deleter.
        Returns whether an import is pending."""
        if self._run("MATCH (m:V:ImportMark) WHERE m.pending = true RETURN 1 AS ok LIMIT 1"):
            self._run("MERGE (:V:Gone {`~id`: $g})", g=f"GONE#{node_id}")
            return True
        return False

    def delete(self, node_id: str) -> int:
        """Hard-delete a node and every edge touching it. Returns edges removed."""
        node_type_of(node_id)
        rows = self._run("MATCH (n:V:Node {`~id`: $id})" + _DEG, id=node_id)
        if not rows:
            raise NotFoundError(f"node {node_id} not found", {"id": node_id})
        node = _node(rows[0])
        # The creation token of the node read here (the same read), if the 1.0 import made it and has not checked
        # it yet. Every write below names it, so none can land on a copy the import makes after another delete
        # went through (code review 87eface #1, 90f3a6e #1a).
        tok = rows[0]["n"].get("_unchecked")
        # A mark already there means another delete of this node came first: this one may be looking at the
        # copy the import made after it. Such a node is not stamped, so whatever happens here the import's check
        # still deletes it; both deletes asked for it gone (code review 90f3a6e #1b). Its own query (Neptune).
        marked = tok is not None and bool(self._run("MATCH (g:V:Gone {`~id`: $g}) RETURN 1 AS ok", g=f"GONE#{node_id}"))
        pending = self._mark_gone(node_id)
        change = self._change(node_id, "delete")
        stamped = pending and tok is not None and not marked
        if stamped:
            # This delete's own stamp on that node, so a failure below can tell it from a copy the import makes
            # again after the delete went through (security review d29bee0 #1).
            try:
                self._run(
                    "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked = $tok SET n._del = $cid",
                    id=node_id,
                    tok=tok,
                    cid=change["cid"],
                )
            except Exception:
                # The delete was never sent: mark that node checked, or the import's check would delete a node the
                # caller was told is still there (code review 7470fd9 #1).
                try:
                    self._run(
                        "MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked = $tok REMOVE n._unchecked, n._del",
                        id=node_id,
                        tok=tok,
                    )
                except Exception:
                    log.exception("could not mark %s checked after its delete failed", node_id)
                raise
        try:
            self._run(f"MATCH (n:V:Node {{`~id`: $id}}) DETACH DELETE n {_CHANGE}", id=node_id, **change)
        except Exception:
            # The caller sees an error and may go on using the node, so it must not be deleted by the import's
            # check with the links made since (code review aa54c2e #1). The mark stays: the delete may still have
            # happened (a client timeout) or another delete of the node may be running, and the mark is what keeps
            # the import from bringing it back (code review 8a84470 #1, security review 8a84470 #1). The node is
            # marked checked instead, so the import leaves it alone, but only while it carries this delete's stamp:
            # a copy the import made again after the delete went through has none, and its check deletes it
            # (security review d29bee0 #1). Plain queries (the Neptune note above); if this fails too (an outage),
            # the original error is raised and the node may go on the rerun (8a84470 #2, accepted).
            if stamped:
                try:
                    self._run(
                        "MATCH (n:V:Node {`~id`: $id}) WHERE n._del = $cid REMOVE n._unchecked, n._del",
                        id=node_id,
                        cid=change["cid"],
                    )
                except Exception:
                    log.exception("could not mark %s checked after its delete failed", node_id)
            raise
        if node.category is Category.ENTITY:
            # The name key goes only while it is still this entity's: after a merge the name resolves to
            # the kept entity, and deleting that key would let the name be created again as a duplicate
            # (code review r54, r55). It goes last, so a failure here leaves only a stale key, which
            # upsert_entity takes back (r56).
            self._run(
                "MATCH (k:V:NameKey {`~id`: $k}) WHERE k.node_id = $id DELETE k",
                k=f"K#{node.type.value}#{node.name_key}",
                id=node_id,
            )
        return node.degree

    def delete_if_unlinked(self, node: Node) -> bool:
        """Delete an entity and its name key, only if it still has no link in or out, in one query: ``link``
        checks that both ends exist in the query that adds the edge, so a link and this delete cannot both
        succeed (code review r51). Never an entity a merge holds. Returns whether it was deleted."""
        if node.category is not Category.ENTITY:
            raise ValidationError("delete_if_unlinked only deletes entities")
        # Never a node the 1.0 import made and has not checked yet (``_unchecked``), and no mark on one: the
        # import's check alone decides those, and it deletes any of them with a mark (code review 6fefba4 #1,
        # 6cbfefc #1). The flag is set only when the import creates the node, so a node read here without it
        # cannot gain it later; the delete below checks it again. The import keeps the keys of a node that is
        # there (code review 83214ad #2).
        if self._run("MATCH (n:V:Node {`~id`: $id}) WHERE n._unchecked IS NOT NULL RETURN 1 AS ok", id=node.id):
            return False
        self._mark_gone(node.id)
        rows = self._run(
            "MATCH (n:V:Node {`~id`: $id}) WHERE n.merge_into IS NULL AND n._unchecked IS NULL "
            "OPTIONAL MATCH (n)-[r]-() WITH n, count(r) AS links WHERE links = 0 "
            "OPTIONAL MATCH (d:V:Node {merge_into: $id}) WITH n, count(d) AS held WHERE held = 0 "
            f"DETACH DELETE n {_CHANGE} RETURN 1 AS gone",
            id=node.id,
            **self._change(node.id, "delete"),
        )
        if not rows:
            return False
        self._run(
            "MATCH (k:V:NameKey {`~id`: $k}) WHERE k.node_id = $id DELETE k",
            k=f"K#{node.type.value}#{node.name_key}",
            id=node.id,
        )
        return True

    def mark_deleting(self, node_id: str) -> None:
        """Flag a node as being deleted, before anything about it is cleaned up: from then on ``link`` and
        ``put_while_exists`` refuse it, so the purge that follows is the last one needed even while the
        delete itself takes seconds (code review r61). Raises ``NotFoundError`` if the node is gone, and
        ``ConflictError`` while a merge holds it (code review r66)."""
        rows = self._run(
            "MATCH (n:V:Node {`~id`: $id}) WHERE n.merge_into IS NULL "
            "OPTIONAL MATCH (d:V:Node {merge_into: $id}) WITH n, count(d) AS held WHERE held = 0 "
            "SET n.deleting = true RETURN 1 AS ok",
            id=node_id,
        )
        if rows:
            return
        flags = self._flags(node_id)
        if flags is None:
            raise NotFoundError(f"node {node_id} not found")
        if flags.get("merge_into") and self._release_orphaned(node_id, str(flags["merge_into"])):
            return self.mark_deleting(node_id)
        if flags.get("merge_into"):
            raise ConflictError(
                "a merge of this entity stopped part way; run it again to finish it", {"into": flags["merge_into"]}
            )
        raise ConflictError(
            "a merge into this entity stopped part way; run it again to finish it", {"from": self._held_by(node_id)}
        )

    def _release(self, duplicate_id: str, into_id: str) -> None:
        """Let go of a merge claim, only while it is still the claim of a merge into ``into_id``."""
        self._run(
            "MATCH (d:V:Node {`~id`: $d}) WHERE d.merge_into = $t REMOVE d.merge_into, d.deleting, d.names_to",
            d=duplicate_id,
            t=into_id,
        )

    def _release_orphaned(self, duplicate_id: str, into_id: str) -> bool:
        """Release the claim of a merge whose kept entity is gone: that merge can never finish, and the
        duplicate must not stay locked for good. Its names, if they had moved, resolve to nothing and are
        taken back by the next write of the name. Whether it was released."""
        if self._flags(into_id) is not None:
            return False
        self._release(duplicate_id, into_id)
        return True

    def _names_moved(self, dup: Node, into_id: str) -> bool:
        """Whether a merge of ``dup`` into ``into_id`` has started pointing its names at the kept entity: from
        then on the duplicate must stay claimed until a rerun finishes it (code review r66, r67). Read from the
        mark the merge writes just before it moves them, not from who owns the key: a 1.0 import can leave the
        duplicate's key naming the kept entity before any merge ran (code review 35f3d97 #1)."""
        rows = self._run("MATCH (d:V:Node {`~id`: $d}) RETURN d.names_to AS t", d=dup.id)
        return bool(rows) and rows[0].get("t") == into_id

    def resumes_merge(self, duplicate_id: str, into_id: str) -> bool:
        """Whether merging ``duplicate_id`` into ``into_id`` finishes a merge whose names have already moved."""
        rows = self._run(
            "MATCH (d:V:Node {`~id`: $d}) WHERE d.merge_into = $t RETURN d.names_to AS t", d=duplicate_id, t=into_id
        )
        return bool(rows) and rows[0].get("t") == into_id

    def _held_by(self, node_id: str) -> list[str]:
        """The duplicates whose unfinished merge goes into ``node_id``."""
        rows = self._run("MATCH (d:V:Node {merge_into: $id}) RETURN d.id AS id", id=node_id)
        return sorted(str(r["id"]) for r in rows)

    def is_deleting(self, node_id: str) -> bool:
        """Whether the node is flagged by ``mark_deleting`` or a merge (a gone node is not)."""
        return bool((self._flags(node_id) or {}).get("deleting"))

    def put_while_exists(self, node_id: str, table_name: str, item: dict[str, Any]) -> None:
        """Write ``item`` to the DynamoDB table ``table_name`` only while node ``node_id`` exists and is not
        being deleted (``mark_deleting``): a vote or a working-on mark (which hold an email) must never outlive
        the purge that runs before a delete (code review r59, r60, r61).

        The graph and the table cannot share a transaction, so the node is checked, the item written, and the
        node checked again: if it started being deleted meanwhile, the item is removed again. The delete
        flags the node before it purges, so an item written in between is removed by the purge or by this
        second check. Raises ``NotFoundError`` if the node is gone or going."""
        if self._ddb is None:
            raise RuntimeError("put_while_exists needs the DynamoDB resource")

        def alive() -> bool:
            flags = self._flags(node_id)
            return flags is not None and not flags.get("deleting")

        if not alive():
            raise NotFoundError(f"node {node_id} not found")
        table = self._ddb.Table(table_name)
        key = {"pk": item["pk"], "sk": item["sk"]}
        previous = table.get_item(Key=key, ConsistentRead=True).get("Item")
        table.put_item(Item=item)
        try:
            still = alive()
        except BaseException:
            # The second check failed (Neptune busy, a timeout): this write is undone, so an item the node may be
            # losing is never added, and the one the caller had before (their earlier vote) is put back rather
            # than lost with it (code review 64c647c #4, 436ea04 #4). Only while the key still holds this write:
            # a purge that removed it, or a newer write, is never undone (code review e91cf5d #1, #6).
            names = {f"#a{i}": k for i, k in enumerate(item)}
            values = {f":v{i}": v for i, v in enumerate(item.values())}
            ours = {
                "ConditionExpression": " AND ".join(f"#a{i} = :v{i}" for i in range(len(item))),
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
            with contextlib.suppress(table.meta.client.exceptions.ConditionalCheckFailedException):
                if previous is None:
                    table.delete_item(Key=key, **ours)
                else:
                    table.put_item(Item=previous, **ours)
            raise
        if not still:
            table.delete_item(Key=key)
            raise NotFoundError(f"node {node_id} not found")

    def release_import_gate(self, table_name: str | None) -> None:
        """Drop the merge gate of any 1.0 import other than ``table_name`` (the one configured, if any): an
        import no longer configured is never finished by a Seed, so its gate would refuse merges for good
        (code review 0fa605c #1). Two queries, so no null parameter ever goes to Neptune (code review 0ce1412 #1)."""
        if table_name is None:
            self._run("MATCH (m:V:ImportMark) WHERE m.pending = true REMOVE m.pending")
        else:
            self._run(
                "MATCH (m:V:ImportMark) WHERE m.pending = true AND m.table <> $t REMOVE m.pending",
                t=table_name,
            )
        # The delete marks only matter while an import is pending (code review 83214ad #5).
        if not self._run("MATCH (m:V:ImportMark) WHERE m.pending = true RETURN 1 AS ok LIMIT 1"):
            self.clear_gone()

    def clear_gone(self) -> None:
        """Delete every delete mark, a bounded batch at a time."""
        clear_gone(self._cypher)  # one loop for both (code review 1529b0d #7)

    def merge_entity(
        self,
        duplicate_id: str,
        into_id: str,
        actor: str,
        *,
        apply: bool = False,
        private: bool = False,
        before_delete: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        """Fold a duplicate entity into the one it is another name for (CTR HC-105/120/124/140). A dry run
        (the default) says what would happen; ``apply`` does it: every edge moves to the kept entity
        (with its writer, confidence and run), links in other nodes' descriptions are pointed at it, it
        gains the duplicate's name and aliases and any text it lacked, every name key of the duplicate
        resolves to the kept entity so the next write of that name lands there, and the duplicate is
        deleted. ``private`` says the duplicate is hidden from viewers (the caller's hider): the kept entity
        is then stamped private before anything moves onto it (security review r66).

        The apply claims the duplicate first (``merge_into``, which also flags it as being deleted, so it
        takes no new link). Every step after that can run again, so a merge that stopped part way is
        finished by running it again into the same entity; until then neither entity can be deleted or
        merged elsewhere. ``before_delete`` runs on the duplicate's id once its names have moved, just before it
        is deleted (the caller purges its votes and marks there, code review 83214ad #1, 1529b0d #1); should it
        fail, the merge stops with its claim kept, and running it again finishes it."""
        if duplicate_id == into_id:
            raise ValidationError("an entity cannot be merged into itself")
        dup, into = self.get(duplicate_id), self.get(into_id)
        if dup.category is not Category.ENTITY or into.category is not Category.ENTITY:
            raise ValidationError("only entities can be merged")
        if dup.type is not into.type and not {dup.type, into.type} <= set(_PRODUCT_OR_TOPIC):
            raise ValidationError(f"a {dup.type.value} cannot be merged into a {into.type.value}")
        dup_flags, into_flags = self._flags(duplicate_id) or {}, self._flags(into_id) or {}
        moved_to = dup_flags.get("merge_into")
        if moved_to and self._release_orphaned(duplicate_id, str(moved_to)):
            dup_flags, moved_to = self._flags(duplicate_id) or {}, None
        if moved_to and moved_to != into_id:
            raise ConflictError(
                "a merge of this entity into another stopped part way; finish that one", {"into": moved_to}
            )
        pending = self._held_by(duplicate_id)
        if pending:
            raise ConflictError(
                "a merge into this entity stopped part way; run it again to finish it", {"from": pending}
            )
        if (dup_flags.get("deleting") and not moved_to) or into_flags.get("deleting") or into_flags.get("merge_into"):
            raise ConflictError("an entity being deleted or merged cannot take part in a merge")
        plan = self._merge_plan(dup, into)[0]
        writes = _merge_round_trips(plan)
        # A rerun of a merge whose names already moved is never refused for its size: only it can finish that
        # merge, so refusing it would leave the duplicate claimed for good (code review a5b165c #1).
        # A claim alone is not enough: one left by a failed release or a cut-off request, before the names moved,
        # is checked like a first apply (code review 8912fa0 #2).
        resuming = moved_to == into_id and self._names_moved(dup, into_id)
        plan["writes"], plan["limit"] = writes, MERGE_WRITES_MAX
        plan["fits"] = resuming or writes <= MERGE_WRITES_MAX  # the preview says what the apply will do (#3)
        if not apply:
            return plan
        if not plan["fits"]:
            if moved_to == into_id:
                # A claim left before the names moved, now too big to finish: let go, as the apply's own failure
                # path does (code review r65), so the duplicate is not locked for good (code review 8912fa0 #2).
                self._release(duplicate_id, into_id)
            raise _merge_too_big(writes)  # refused before the claim, so nothing is left half done
        if self._run("MATCH (m:V:ImportMark) WHERE m.pending = true RETURN 1 AS ok LIMIT 1"):
            # The edge pass would skip every 1.0 edge of a duplicate merged away before it ran (code review
            # cdba815 #2): merges wait for the import, which a Seed run finishes (a deploy runs the Seed only
            # when its function changed: code review 6a25c2f #1).
            # A part-done merge waits too: finishing it now would delete the duplicate before the import brings in
            # its last 1.0 edges (code review 0158793 #3).
            raise ConflictError(
                ("this merge is part done, but " if resuming else "")
                + "the 1.0 graph import is still bringing in relationships; run the Seed function again "
                "(aws lambda invoke --cli-read-timeout 0 --function-name <the BackendSeed function> out.json) until "
                "graph_imported.finished is true (a run with no graph_imported has nothing left to import), then "
                + ("run the merge again to finish it" if resuming else "merge")
            )
        claimed = self._run(
            "MATCH (d:V:Node {`~id`: $d}), (t:V:Node {`~id`: $t}) "
            "WHERE ((d.merge_into IS NULL AND d.deleting IS NULL) OR d.merge_into = $t) "
            "AND t.deleting IS NULL AND t.merge_into IS NULL "
            "OPTIONAL MATCH (x:V:Node {merge_into: $d}) WITH d, t, count(x) AS held WHERE held = 0 "
            "SET d.merge_into = $t, d.deleting = true RETURN 1 AS ok",
            d=duplicate_id,
            t=into_id,
        )
        if not claimed:
            raise ConflictError("an entity being deleted or merged cannot take part in a merge")
        # Read again under the claim: the snapshot above may predate a write the claim has since shut out.
        dup = self.get(duplicate_id)
        try:
            return self._apply_merge(
                dup, self.get(into_id), actor, private, resuming=resuming, before_delete=before_delete
            )
        except Exception:
            # Stopped before the duplicate's name moved: the claim goes, so the duplicate can be merged
            # elsewhere or deleted (code review r65). After the name moved only a rerun into the same entity
            # may finish it, so the claim stays. A failing clean-up is logged and the merge's own error goes up
            # (code review 97d55b4 #7); the claim then stays, and a rerun into the same entity finishes the merge.
            try:
                if not self._names_moved(dup, into_id):
                    self._release(duplicate_id, into_id)
            except Exception:
                log.exception("merge of %s into %s: could not release the merge claim", duplicate_id, into_id)
            raise

    def _merge_plan(self, dup: Node, into: Node) -> tuple[dict[str, Any], list[tuple[Edge, str, str]], dict[str, Node]]:
        duplicate_id, into_id = dup.id, into.id
        moves: list[tuple[Edge, str, str]] = []
        dropped: list[dict[str, str]] = []
        for e in self.edges(duplicate_id, limit=None):
            src = into_id if e.source == duplicate_id else e.source
            dst = into_id if e.target == duplicate_id else e.target
            try:
                if src == dst:
                    raise ValidationError("it would link the kept entity to itself")
                Registry.check_edge(e.type, node_type_of(src), node_type_of(dst))
            except ValidationError as why:
                dropped.append({"from": e.source, "type": e.type.value, "to": e.target, "why": why.message})
                continue
            moves.append((e, src, dst))
        link = _link_to(duplicate_id)
        # Every neighbour's description is checked, also one whose edge is dropped (a self-link, or a type the
        # kept entity cannot take) and the kept entity's own (code review 90bfd66 #1).
        ends = {o for e, src, dst in moves for o in (src, dst)} | {o for d in dropped for o in (d["from"], d["to"])}
        others = self.get_many((ends | {into_id}) - {duplicate_id})
        rewrite = sorted(n.id for n in others.values() if link.search(n.description))
        aliases = [a for a in dict.fromkeys([dup.title, *dup.aliases]) if a not in into.aliases and a != into.title]
        # The kept entity keeps at most ALIASES_MAX aliases, so the report names only those that fit, and the
        # rest as dropped (code review 4447855 #4).
        room = max(0, ALIASES_MAX - len(into.aliases))
        aliases, aliases_dropped = aliases[:room], aliases[room:]
        report: dict[str, Any] = {
            "duplicate": duplicate_id,
            "into": into_id,
            "applied": False,
            "edges": len(moves) + len(dropped),
            "moved": len(moves),
            "dropped": dropped,
            "redirected": [],
            "aliases_added": aliases,
            "aliases_dropped": aliases_dropped,
            "descriptions_rewritten": rewrite,
        }
        return report, moves, others

    def _apply_merge(
        self,
        dup: Node,
        into: Node,
        actor: str,
        private: bool,
        *,
        resuming: bool = False,
        before_delete: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        duplicate_id, into_id = dup.id, into.id
        report, moves, _ = self._merge_plan(dup, into)
        if not resuming and _merge_round_trips(report) > MERGE_WRITES_MAX:
            # Read again under the claim, the plan may have grown: refused before any write, and the caller
            # releases the claim (code review 2e69df0 #2).
            raise _merge_too_big(_merge_round_trips(report))
        report["applied"] = True
        if (private or dup.private) and not into.private:
            # Stamped before any edge, name or text moves onto it, so nothing hidden is ever shown (security
            # review r66).
            into = self.update(into_id, {"private": True}, into.version, actor)
        for e, src, dst in moves:
            try:
                self.link(src, e.type, dst, e.created_by or actor, confidence=e.confidence, run_id=e.run_id)
            except NotFoundError:
                # The kept entity is claimed by this merge and not flagged, so the other end refused: being
                # deleted, the edge goes with it (code review r63); held by its own unfinished merge, that merge
                # must finish first (code review r71).
                other = src if dst == into_id else dst
                held = (self._flags(other) or {}).get("merge_into")
                if held == into_id:
                    # Both ends are being merged into the kept entity: the edge would link it to itself, so it
                    # goes, as the other merge drops it too. Neither waits for the other (code review r72).
                    report["moved"] -= 1
                    report["dropped"].append(
                        {
                            "from": e.source,
                            "type": e.type.value,
                            "to": e.target,
                            "why": "it would link the kept entity to itself",
                        }
                    )
                    continue
                if held:
                    raise ConflictError(
                        "a linked entity's merge stopped part way; finish it first", {"entity": other, "into": held}
                    ) from None
                report["moved"] -= 1
                report["dropped"].append(
                    {"from": e.source, "type": e.type.value, "to": e.target, "why": "being deleted"}
                )
        link = _link_to(duplicate_id)
        rewritten: list[str] = []
        kept: list[str] = []
        for node_id in report["descriptions_rewritten"]:
            # Gone since the plan: nothing to rewrite; edited meanwhile: read again once (code review 5648b3a #2).
            for attempt in (1, 2):  # pragma: no branch - the second attempt always breaks
                try:
                    node = self.get(node_id)
                except NotFoundError:
                    break
                if not link.search(node.description):  # the link was edited out meanwhile (a7aa2f8 #7)
                    break
                # Only links to this id, not to a longer id it begins (code review 6de11ef #5).
                text = link.sub(f"/insights/nodes/{into_id}", node.description)
                if len(text) > DESCRIPTION_MAX:  # the longer id would make it too long (code review a7aa2f8 #1)
                    log.warning(
                        "merge of %s: %s keeps its old link, the new one would make it too long", duplicate_id, node_id
                    )
                    kept.append(node_id)  # named in the report (code review 13fe7df #1)
                    break
                try:
                    self.update(node_id, {"description": text}, node.version, actor)
                    rewritten.append(node_id)
                    break
                except NotFoundError:  # deleted since the read (code review 4d45f0b #1)
                    break
                except ValidationError as err:  # some other field of an older node (code review 02686e3 #2)
                    log.warning("merge of %s: %s keeps its old link: %s", duplicate_id, node_id, err)
                    kept.append(node_id)
                    break
                except ConflictError:
                    flags = self._flags(node_id)
                    if flags is None:  # deleted between update's read and its write (a7aa2f8 #2)
                        break
                    if flags.get("deleting"):  # going anyway: no dead link left to report (code review 6de11ef #4)
                        break
                    if attempt == 2 or flags.get("merge_into"):  # named, not a failed merge (code review 078d908 #3)
                        why = "it is being merged" if flags.get("merge_into") else "it kept changing"
                        log.warning("merge of %s: %s keeps its old link, %s", duplicate_id, node_id, why)
                        kept.append(node_id)
                        break
        report["descriptions_rewritten"] = rewritten  # only the rewrites made (code review a7aa2f8 #6)
        report["descriptions_kept"] = kept
        # A resumed merge lists only the rewrites it made itself: the first attempt's are not known (13fe7df #4).
        report["resumed"] = resuming
        # The duplicate's own text, copied onto a kept entity that has none, links to the kept entity instead
        # (code review b6bd14f #1).
        to_into = f"/insights/nodes/{into_id}"
        # Only the description: a summary is plain text, shown as text, so it holds no link (code review 83f5b97
        # #3). Kept as it is when the longer id would take it over the limit, so the merge still completes (code
        # review 73d990a #1), and reported when it is copied (code review 83f5b97 #1).
        into_now = self.get(into_id)
        text = link.sub(to_into, dup.description)
        too_long = len(text) > DESCRIPTION_MAX
        if too_long:
            text = dup.description
        # Merged fields that do not pass validation (the kept entity's own from a 1.0 import, or the duplicate's
        # for the kept entity's type) leave the kept entity as it is, and the merge still finishes, rather than fail
        # after every edge moved (code review 5f2c465 #1). The report then claims nothing was copied (d8c3a68 #2, #3).
        # A kept entity written meanwhile (a module's upsert) is read again once (code review 204a46b #1); changing
        # again, the conflict goes up as a 409: the names have not moved, so the claim is released and running the
        # merge again finishes it with nothing lost (code review 025579c #2).
        report["into_not_filled"] = None
        not_filled: str | None = None
        for attempt in (1, 2):  # pragma: no branch - the second attempt breaks or raises
            try:
                self._merge_into(
                    into_now, replace(dup, aliases=tuple(report["aliases_added"]), description=text), actor
                )
                break
            except ValidationError as err:
                not_filled = err.message
                break
            except ConflictError:
                if attempt == 2:
                    raise
                into_now = self.get(into_id)
        report["into_not_filled_text"] = None
        if not_filled is not None:
            log.warning("merge of %s: nothing was copied onto %s: %s", duplicate_id, into_id, not_filled)
            report["into_not_filled"] = not_filled
            report["aliases_dropped"] = [*report["aliases_added"], *report["aliases_dropped"]]
            report["aliases_added"] = []
            # The duplicate goes, so the text that was not copied is handed back for the admin to add by hand
            # (code review 3f5f402 #1). In the reply only: the audit keeps the reason, not the text.
            report["into_not_filled_text"] = {
                "summary": dup.summary,
                "description": dup.description,
                "attributes": dict(dup.attributes),  # code review 025579c #3
            }
        elif too_long and not into_now.description and link.search(text):
            # Decided on the kept entity as it was when the copy went in, so a retry that found it filled meanwhile
            # lists nothing (code review 3f5f402 #3).
            log.warning("merge of %s: the copied description keeps its old link, the new one is too long", duplicate_id)
            kept.append(into_id)
        # Every name that resolves to the duplicate (its own, and those of entities merged into it before)
        # points at the kept entity before the duplicate goes: no moment when a name is free, and no redirect
        # left pointing at a deleted entity (code review r56, r57). The duplicate's own key is created if it is
        # missing; a third entity's key is never touched.
        # Marked in the same query as the moves, so the mark and the moves commit together or not at all (code
        # review 35f3d97 #1).
        self._run(
            "MATCH (d:V:Node {`~id`: $d}) SET d.names_to = $t "
            "WITH d MATCH (k:V:NameKey) WHERE k.node_id = $d SET k.node_id = $t",
            d=duplicate_id,
            t=into_id,
        )
        own = f"K#{dup.type.value}#{dup.name_key}"
        with contextlib.suppress(DuplicateId):
            self._run("CREATE (:V:NameKey {`~id`: $k, key: $k, node_id: $t})", k=own, t=into_id)
        if before_delete is not None:
            # Past the point a merge is released (the names have moved), so a failure keeps the claim and the
            # duplicate's votes are never lost on an entity that stays; the claim shuts out new ones meanwhile
            # (code review 83214ad #1, 3704886 #3, 1529b0d #1).
            try:
                before_delete(duplicate_id)
            except Exception as err:
                # A 409, as running the merge again finishes it; logged with its cause so a failure that never
                # clears is seen (code review a9dac6f #5).
                log.exception(
                    "merge of %s into %s: could not clear the duplicate's votes and marks", duplicate_id, into_id
                )
                raise ConflictError(
                    "the merge is done but the duplicate's votes and marks could not be cleared yet; "
                    "run the merge again to finish it (once any 1.0 graph import has finished)",
                    {"into": into_id},
                ) from err
        self._mark_gone(duplicate_id)
        self._run(
            f"MATCH (n:V:Node {{`~id`: $id}}) DETACH DELETE n {_CHANGE}",
            id=duplicate_id,
            **self._change(duplicate_id, "delete"),
        )
        return report

    def entity_hygiene(self, cap: int = 5000, show: int = 100) -> dict[str, Any]:
        """What an administrator tidies (CTR HC-120/124/140): entities with no links at all, and groups of
        entities that look like one thing (the same name under another spelling, an alias that is
        another entity's name), each group with the best-linked entity first, as the one to keep."""
        orphans: list[Node] = []
        by_key: dict[str, list[Node]] = {}
        scanned = 0
        for node_type in sorted(ENTITIES, key=lambda t: t.value):
            for node in self.iterate(node_type, cap=cap):
                scanned += 1
                if node.degree == 0:
                    orphans.append(node)
                names = [node.title, *node.aliases, *_name_variants(node.title, node.type)]
                group = "pt" if node.type in _PRODUCT_OR_TOPIC else node.type.value
                for key in {k for n in names if (k := NameNormalizer.key_or_none(n))}:  # code review r58, r59
                    by_key.setdefault(f"{group}#{key}", []).append(node)
        groups: dict[tuple[str, ...], list[Node]] = {}
        for nodes in by_key.values():
            unique = {n.id: n for n in nodes}
            if len(unique) > 1:
                ordered = sorted(unique.values(), key=lambda n: (-n.degree, n.created_at, n.id))
                groups[tuple(n.id for n in ordered)] = ordered

        def brief(n: Node) -> dict[str, Any]:
            return {"id": n.id, "type": n.type.value, "title": n.title, "degree": n.degree}

        likely = sorted(groups.values(), key=lambda g: (-sum(n.degree for n in g), g[0].id))
        return {
            "scanned": scanned,
            "orphans": [brief(n) for n in sorted(orphans, key=lambda n: n.created_at)[:show]],
            "orphan_count": len(orphans),
            "duplicates": [[brief(n) for n in g] for g in likely[:show]],
            "duplicate_count": len(likely),
        }

    # ---- listings ------------------------------------------------------------------

    def _listing(
        self,
        kind: str,
        sort: str,
        node_type: NodeType,
        insight_kind: str | None,
        limit: int,
        cursor: str | None,
        ascending: bool,
        after: str | None = None,
    ) -> Page:
        """One page of nodes of a type ordered by ``sort`` (``updated_at`` or ``created_at``) then id, with a
        keyset cursor: a page never repeats or skips a node that was written while someone paged."""
        if node_type is NodeType.INSIGHT and not insight_kind:
            raise ValidationError("insight listing needs an insight_kind")
        size = max(1, min(limit, MAX_PAGE))
        where = ["n.type = $type"]
        params: dict[str, Any] = {"type": node_type.value, "lim": size + 1}
        if node_type is NodeType.INSIGHT:
            where.append("n.insight_kind = $kind")
            params["kind"] = insight_kind
        if after:
            # A timestamp (strictly after that millisecond) or an item's ``<updated_at>#<id>`` (strictly after
            # that item).
            when, _, after_id = after.partition("#")
            if after_id:
                where.append(f"(n.{sort} > $aw OR (n.{sort} = $aw AND n.id > $ai))")
                params.update(aw=when, ai=after_id)
            else:
                where.append(f"n.{sort} > $aw")
                params["aw"] = when
        position = _decode_position(cursor, kind)
        cmp, order = (">", "ASC") if ascending else ("<", "DESC")
        if position:
            where.append(f"(n.{sort} {cmp} $ps OR (n.{sort} = $ps AND n.id {cmp} $pi))")
            params.update(ps=position[0], pi=position[1])
        rows = self._run(
            f"MATCH (n:V:Node) WHERE {' AND '.join(where)} "
            f"WITH n ORDER BY n.{sort} {order}, n.id {order} LIMIT $lim" + _DEG,
            **params,
        )
        nodes = sorted((_node(r) for r in rows), key=lambda n: (getattr(n, sort), n.id), reverse=not ascending)
        more = len(nodes) > size
        nodes = nodes[:size]
        next_cursor = _encode_position(kind, getattr(nodes[-1], sort), nodes[-1].id) if more and nodes else None
        return Page(nodes, next_cursor)

    def recent(
        self,
        node_type: NodeType,
        *,
        insight_kind: str | None = None,
        after: str | None = None,
        limit: int = 25,
        cursor: str | None = None,
        oldest_first: bool = False,
    ) -> Page:
        """Nodes of a type by ``updated_at``, the clock the modules' cursors follow."""
        return self._listing(
            "recent" + ("-asc" if oldest_first else ""),
            "updated_at",
            node_type,
            insight_kind,
            limit,
            cursor,
            oldest_first,
            after,
        )

    def newest(
        self, node_type: NodeType, *, insight_kind: str | None = None, limit: int = 25, cursor: str | None = None
    ) -> Page:
        """Outputs newest-created first, for people's lists (``recent`` orders by updated_at, for the
        modules' cursors): a one-character agent edit must not float an old output to the top (B3-052)."""
        if node_type.category is not Category.OUTPUT:
            return Page([], None)
        return self._listing("newest", "created_at", node_type, insight_kind, limit, cursor, False)

    def iterate(self, node_type: NodeType, *, insight_kind: str | None = None, cap: int = 5000) -> Iterator[Node]:
        cursor: str | None = None
        seen = 0
        while True:
            page = self.recent(node_type, insight_kind=insight_kind, limit=MAX_PAGE, cursor=cursor)
            for node in page.items:
                seen += 1
                yield node
                if seen >= cap:
                    return
            if not page.cursor:
                return
            cursor = page.cursor

    # ---- edges ---------------------------------------------------------------------

    def link(
        self,
        source_id: str,
        edge: EdgeType,
        target_id: str,
        actor: str,
        *,
        confidence: float | None = None,
        run_id: str | None = None,
    ) -> tuple[Edge, bool]:
        if source_id == target_id:
            raise ValidationError("a node cannot link to itself")
        src_type, dst_type = node_type_of(source_id), node_type_of(target_id)
        Registry.check_edge(edge, src_type, dst_type)
        if confidence is not None and not 0.0 <= confidence <= 1.0:
            raise ValidationError("confidence must be between 0 and 1")
        props: dict[str, Any] = {
            "source": source_id,
            "target": target_id,
            "edge_type": edge.value,
            "created_by": actor,
            "created_at": iso(self._clock.now()),
        }
        if confidence is not None:
            props["confidence"] = confidence
        if run_id:
            props["run_id"] = run_id
        try:
            rows = self._run(
                # Never onto a node being deleted or merged away: its edges were already read (code review r62).
                "MATCH (a:V:Node {`~id`: $s}), (b:V:Node {`~id`: $t}) "
                "WHERE a.deleting IS NULL AND b.deleting IS NULL "
                f"CREATE (a)-[r{_rel(edge)} {{`~id`: $eid}}]->(b) SET r += $p RETURN 1 AS ok",
                s=source_id,
                t=target_id,
                eid=_edge_id(source_id, edge, target_id),
                p=props,
            )
        except DuplicateId:
            existing = self._get_edge(source_id, edge, target_id)
            if existing is None:
                raise ConflictError("the link is being changed concurrently; retry") from None
            return existing, False
        if not rows:
            raise NotFoundError("both nodes must exist before they can be linked", {"from": source_id, "to": target_id})
        return _edge(props), True

    def unlink(self, source_id: str, edge: EdgeType, target_id: str) -> bool:
        rows = self._run(
            f"MATCH (a:V:Node {{`~id`: $s}})-[r{_rel(edge)}]->(b:V:Node {{`~id`: $t}}) DELETE r RETURN count(*) AS c",
            s=source_id,
            t=target_id,
        )
        return bool(rows and int(rows[0]["c"]))

    def _get_edge(self, source_id: str, edge: EdgeType, target_id: str) -> Edge | None:
        rows = self._run(
            f"MATCH (a:V:Node {{`~id`: $s}})-[r{_rel(edge)}]->(b:V:Node {{`~id`: $t}}) RETURN properties(r) AS r",
            s=source_id,
            t=target_id,
        )
        return _edge(rows[0]["r"]) if rows else None

    def _edges_dir(self, node_id: str, direction: str, edge: EdgeType | None, limit: int | None) -> list[Edge]:
        pattern = "(a)-[r{t}]->(b:V:Node)" if direction == "out" else "(b:V:Node)-[r{t}]->(a)"
        lim = " LIMIT $lim" if limit is not None else ""
        rows = self._run(
            "MATCH (a:V:Node {`~id`: $id}) MATCH "
            + pattern.format(t=_rel(edge))
            + f" RETURN properties(r) AS r ORDER BY b.id{lim}",
            id=node_id,
            **({"lim": limit} if limit is not None else {}),
        )
        return [_edge(row["r"]) for row in rows]

    def newest_links(
        self,
        node_id: str,
        *,
        direction: str,
        edge_types: Iterable[EdgeType],
        node_types: Iterable[NodeType],
        per_type: int,
    ) -> list[Edge]:
        """The newest ``per_type`` links of each (edge type, node type) pair: ids are time-ordered within a type
        (uuid7), so each pair's highest ids are its newest links. Per pair, so a busy pair never crowds out the
        rest (code review r8)."""
        if direction not in ("in", "out"):
            raise ValidationError("direction must be in or out")
        pattern = "(a)-[r{t}]->(b:V:Node)" if direction == "out" else "(b:V:Node)-[r{t}]->(a)"
        found: list[Edge] = []
        for edge in edge_types:
            for node_type in node_types:
                rows = self._run(
                    "MATCH (a:V:Node {`~id`: $id}) MATCH "
                    + pattern.format(t=_rel(edge))
                    + " WHERE b.type = $nt RETURN properties(r) AS r ORDER BY b.id DESC LIMIT $n",
                    id=node_id,
                    nt=node_type.value,
                    n=per_type,
                )
                found += [_edge(row["r"]) for row in rows]
        return found

    def edges(
        self,
        node_id: str,
        *,
        direction: str = "both",
        edge: EdgeType | None = None,
        limit: int | None = MAX_EDGES_PER_HOP,
        consistent: bool = False,
    ) -> list[Edge]:
        """A node's edges, up to ``limit`` (``None``: all of them). Every read is consistent on Neptune's
        writer, so ``consistent`` is accepted and needs nothing more."""
        del consistent
        if direction not in ("in", "out", "both"):
            raise ValidationError("direction must be in, out or both")
        if direction != "both":
            return self._edges_dir(node_id, direction, edge, limit)
        out = self._edges_dir(node_id, "out", edge, limit)
        inc = self._edges_dir(node_id, "in", edge, limit)
        if limit is None or len(out) + len(inc) <= limit:
            return out + inc
        # Both directions share the cap, so a node with many outgoing links still shows its incoming ones
        # (code review 3286fc3 #6): each side gets half, and a side with fewer leaves the rest to the other.
        half = limit // 2
        take_in = min(len(inc), max(half, limit - len(out)))
        return out[: limit - take_in] + inc[:take_in]

    def _edges_many(
        self,
        node_ids: list[str],
        capped: set[str] | None = None,
        edge_types: set[EdgeType] | None = None,
        node_types: set[NodeType] | None = None,
    ) -> dict[str, list[Edge]]:
        """Every node's edges (each capped at ``MAX_EDGES_PER_HOP``), with the cap applied in the graph so a
        node with thousands of links never sends them all (code review 64c647c #5): the nodes within the cap
        are read in one query, each busier node on its own with a ``LIMIT``. The ids of the nodes whose edges
        were cut are added to ``capped`` (code review e0762b1 #4). ``edge_types`` and ``node_types`` filter in
        the graph, before the cap and the count, so a busy node's other links cannot crowd out the wanted ones
        (code review 4447855 #1)."""
        out: dict[str, list[Edge]] = {i: [] for i in node_ids}
        if not node_ids:
            return out
        where, params = "", {}
        if edge_types is not None:
            where += " AND type(r) IN $types"
            params["types"] = sorted(EdgeType(t).value for t in edge_types)
        if node_types is not None:
            where += " AND b.type IN $nts"
            params["nts"] = sorted(NodeType(t).value for t in node_types)
        degrees = self._run(
            "MATCH (a:V:Node)-[r]-(b:V:Node) WHERE a.id IN $ids" + where + " RETURN a.id AS at, count(r) AS n",
            ids=node_ids,
            **params,
        )
        busy = sorted(str(row["at"]) for row in degrees if int(row["n"]) > MAX_EDGES_PER_HOP)
        if capped is not None:
            capped.update(busy)
        light = [i for i in node_ids if i not in set(busy)]
        if light:
            rows = self._run(
                "MATCH (a:V:Node)-[r]-(b:V:Node) WHERE a.id IN $ids"
                + where
                + " RETURN a.id AS at, properties(r) AS r ORDER BY a.id, b.id",
                ids=light,
                **params,
            )
            for row in rows:
                out.setdefault(str(row["at"]), []).append(_edge(row["r"]))
        for node_id in busy:
            # Each direction on its own, the cap split as in edges() (code review 3286fc3 #6): a node with
            # many outgoing links still shows its incoming ones (code review 7e7011f #3).
            sides = [
                [
                    _edge(row["r"])
                    for row in self._run(
                        "MATCH (a:V:Node {`~id`: $id})"
                        + arrow
                        + "(b:V:Node) WHERE true"
                        + where
                        + " RETURN properties(r) AS r ORDER BY b.id LIMIT $lim",
                        id=node_id,
                        lim=MAX_EDGES_PER_HOP,
                        **params,
                    )
                ]
                for arrow in ("-[r]->", "<-[r]-")
            ]
            outgoing, incoming = sides
            take_in = min(len(incoming), max(MAX_EDGES_PER_HOP // 2, MAX_EDGES_PER_HOP - len(outgoing)))
            out[node_id] = outgoing[: MAX_EDGES_PER_HOP - take_in] + incoming[:take_in]
        return out

    def prune(
        self, node_id: str, limit: int, keep: EdgeType | None = None, kept: int = 0, *, stop: float | None = None
    ) -> int:
        """Remove up to ``limit`` of a node's edges, so a node with more links than one request can delete is
        taken apart over several sweeps (B3-069). Edges of type ``keep`` are left in place (an idea's drafts must
        not lose their link, code review r59); ``kept`` says how many of them the node has at most, so the read
        stays bounded at ``limit + kept`` edges (code review r60). It stops once ``time.monotonic()`` passes
        ``stop`` (code review 9ea1209 #1). Returns how many went."""
        removed = 0
        found = self.edges(node_id, limit=limit + (kept if keep is not None else 0))
        for e in [e for e in found if e.type is not keep][:limit]:
            if stop is not None and time.monotonic() >= stop:
                break
            removed += int(self.unlink(e.source, e.type, e.target))
        return removed

    def neighborhood(
        self,
        node_id: str,
        *,
        depth: int = 1,
        edge_types: Iterable[EdgeType] | None = None,
        node_types: Iterable[NodeType] | None = None,
        max_nodes: int = 150,
        blocked: Callable[[Node], bool] | None = None,
        offset: int | None = None,
    ) -> Neighborhood:
        """``blocked`` nodes are dropped before the next hop, so a caller that may not read a node
        cannot reach anything only that node connects to (and never learns it is there). ``offset`` pages
        through a node's direct neighbours (depth 1 only), in a stable order, ``max_nodes - 1`` at a time."""
        if not 1 <= depth <= MAX_BFS_DEPTH:
            raise ValidationError(f"depth must be between 1 and {MAX_BFS_DEPTH}")
        allowed_edges = set(edge_types) if edge_types else None
        allowed_nodes = set(node_types) if node_types else None
        root = self.get(node_id)
        if offset is not None:
            if depth != 1 or offset < 0:
                raise ValidationError("offset pages direct neighbours only: depth 1 and an offset of 0 or more")
            return self._neighbour_page(root, offset, max_nodes, allowed_edges, allowed_nodes, blocked)
        frontier, seen_nodes = [node_id], {node_id}
        edges: dict[tuple[str, str, str], Edge] = {}
        truncated = False
        for _ in range(depth):
            nxt: list[str] = []
            capped: set[str] = set()
            by_node = self._edges_many(frontier, capped, allowed_edges, allowed_nodes)
            # A busy node's links were cut to the hop cap, so the view is not complete (code review e0762b1 #4).
            truncated = truncated or bool(capped)
            for current in frontier:
                for e in by_node.get(current, []):
                    if allowed_edges is not None and e.type not in allowed_edges:
                        continue
                    other = e.target if e.source == current else e.source
                    if allowed_nodes is not None and node_type_of(other) not in allowed_nodes:
                        continue
                    edges[(e.source, e.type.value, e.target)] = e
                    if other not in seen_nodes:
                        if len(seen_nodes) >= max_nodes:
                            truncated = True
                            continue
                        seen_nodes.add(other)
                        nxt.append(other)
            if blocked is not None and nxt:
                reachable = self.get_many(nxt)
                hidden = {i for i in nxt if i not in reachable or blocked(reachable[i])}
                seen_nodes -= hidden
                nxt = [i for i in nxt if i not in hidden]
            frontier = nxt
            if not frontier:
                break
        nodes = self.get_many(seen_nodes)
        if blocked is not None:
            # Read again here, so the rule runs again: a node made private during the walk is dropped
            # (code review 7e7011f #1).
            nodes = {i: n for i, n in nodes.items() if not blocked(n)}
        # A node dropped here (made private, or deleted, during the walk) may have been the only way to others found
        # through it: keep only what the root still reaches over the edges left (code review b95589b #1, e323cd1 #3).
        nodes[root.id] = root
        links: dict[str, set[str]] = {}
        for e in edges.values():
            if e.source in nodes and e.target in nodes:
                links.setdefault(e.source, set()).add(e.target)
                links.setdefault(e.target, set()).add(e.source)
        reach, todo = {root.id}, [root.id]
        while todo:
            for j in links.get(todo.pop(), set()) - reach:
                reach.add(j)
                todo.append(j)
        nodes = {i: n for i, n in nodes.items() if i in reach}
        kept = [e for e in edges.values() if e.source in nodes and e.target in nodes]
        return Neighborhood([nodes[i] for i in seen_nodes if i in nodes], kept, truncated)

    def _neighbour_page(
        self,
        root: Node,
        offset: int,
        max_nodes: int,
        allowed_edges: set[EdgeType] | None,
        allowed_nodes: set[NodeType] | None,
        blocked: Callable[[Node], bool] | None,
    ) -> Neighborhood:
        by_other: dict[str, list[Edge]] = {}
        # Every edge, not the per-hop cap: the pager's total and its later pages need them all, and only the
        # one node's edges are read (code review 64c647c #7).
        for e in self.edges(root.id, limit=None):
            if allowed_edges is not None and e.type not in allowed_edges:
                continue
            other = e.target if e.source == root.id else e.source
            if other == root.id or (allowed_nodes is not None and node_type_of(other) not in allowed_nodes):
                continue
            by_other.setdefault(other, []).append(e)
        ordered = sorted(by_other)
        if blocked is not None:
            # Filtered before paging, so the total and the pages count only what the caller may see:
            # a hidden neighbour is never counted (security review r7).
            # Without the degree counts: the rule reads only a node's own fields, and a hub's thousands of
            # neighbours would each cost two edge counts (code review 4447855 #2). The page's nodes are read
            # again with their counts.
            found = self.get_many(ordered, degrees=False)
            ordered = [i for i in ordered if i in found and not blocked(found[i])]
            size = max(max_nodes - 1, 1)
            page = ordered[offset : offset + size]
            # The rule runs again on this read: a node made private since the light read is not returned
            # (code review 7e7011f #1), nor counted (b95589b #4), and the page is filled again from the
            # neighbours after it, so the client's next offset skips none (e323cd1 #1).
            nodes = {i: n for i, n in self.get_many(page).items() if not blocked(n)}
            gone = set(page) - nodes.keys()
            while gone:
                ordered = [i for i in ordered if i not in gone]
                more = [i for i in ordered[offset : offset + size] if i not in nodes]
                if not more:
                    break
                fresh = {i: n for i, n in self.get_many(more).items() if not blocked(n)}
                nodes.update(fresh)
                gone = set(more) - fresh.keys()
            page = ordered[offset : offset + size]
        else:
            page = ordered[offset : offset + max(max_nodes - 1, 1)]
            nodes = self.get_many(page)
        kept = [e for i in page if i in nodes for e in by_other[i]]
        truncated = offset + len(page) < len(ordered)
        return Neighborhood([root, *(nodes[i] for i in page if i in nodes)], kept, truncated, len(ordered), offset)

    # ---- the search index's outbox -------------------------------------------------

    def pending_changes(self, limit: int = 500) -> list[dict[str, str]]:
        """The oldest outbox entries: ``{"cid", "node_id", "op"}``, ``op`` being ``upsert`` or ``delete``."""
        rows = self._run(
            "MATCH (c:V:GraphChange) RETURN c.cid AS cid, c.node_id AS node_id, c.op AS op "
            "ORDER BY c.at, c.cid LIMIT $lim",
            lim=limit,
        )
        return [{"cid": str(r["cid"]), "node_id": str(r["node_id"]), "op": str(r["op"])} for r in rows]

    def oldest_change_at(self) -> str | None:
        """When the oldest outbox entry was written, or None with nothing pending: the indexer's backlog."""
        rows = self._run("MATCH (c:V:GraphChange) RETURN min(c.at) AS at")
        at = rows[0]["at"] if rows else None
        return str(at) if at else None

    def ack_changes(self, change_ids: list[str]) -> None:
        """Drop the outbox entries the indexer has applied."""
        if change_ids:
            self._run("MATCH (c:V:GraphChange) WHERE c.cid IN $ids DELETE c", ids=change_ids)

    def node_ids(self, after: str = "", limit: int = 500) -> list[str]:
        """Node ids in id order, a page at a time: a full reindex walks them."""
        rows = self._run(
            "MATCH (n:V:Node) WHERE n.id > $after RETURN n.id AS id ORDER BY n.id LIMIT $lim", after=after, lim=limit
        )
        return [str(r["id"]) for r in rows]


_PRODUCT_OR_TOPIC = (NodeType.PRODUCT, NodeType.TOPIC)
_TRAILING_ALIAS = re.compile(r"\s*\([^()]{1,60}\)\s*$")
# The words a name can gain or lose and still be the same entity (CTR HC-118, QA-082).
ENTITY_KIND_WORDS = ("SDK", "framework", "library", "toolkit")
ENTITY_VENDOR_WORDS = ("AWS", "Amazon")
# A company's legal form: "Acme Corp", "Acme Corporation" and "Acme Inc." are one company (campaign r2).
ENTITY_LEGAL_WORDS = frozenset(
    {
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "ltd",
        "limited",
        "llc",
        "plc",
        "gmbh",
        "ag",
        "pte",
        "pty",
        "bhd",
        "tbk",
    }
)
_KIND_LOWER = {w.lower() for w in ENTITY_KIND_WORDS}
_VENDOR_LOWER = {w.lower() for w in ENTITY_VENDOR_WORDS}


def _name_variants(name: str, node_type: NodeType | None = None) -> list[str]:
    """Other spellings of the same entity name, not the name itself, both ways: "Model Context Protocol
    (MCP)" -> "Model Context Protocol"; "Strands Agents SDK" <-> "Strands Agents" <-> "AWS Strands
    Agents". A word is dropped or added only when two or more words remain, so "Lambda" never pairs
    with "Lambda SDK" or "AWS Lambda". Words, not letters: "AWSome Awards" is left alone."""
    stripped = name.strip()
    base = _TRAILING_ALIAS.sub("", stripped).strip() or stripped
    words = base.split()
    if len(words) >= 3 and words[0].lower() in _VENDOR_LOWER:
        words = words[1:]
    if len(words) >= 3 and words[-1].lower() in _KIND_LOWER:
        words = words[:-1]
    # A company's legal form, only as the last word of an organization's name and only when a word is
    # left: "Acme Corp" -> "Acme", never "Co Op Bank" -> "Op Bank" or a topic's "Limited Liability".
    legal = (
        words[:-1]
        if node_type is NodeType.ORGANIZATION
        and len(words) >= 2
        and words[-1].lower().rstrip(".,") in ENTITY_LEGAL_WORDS
        else words
    )
    variants = [base, " ".join(words), *([" ".join(legal)] if legal != words else [])]
    if len(words) >= 2:
        for vendor in ENTITY_VENDOR_WORDS:
            variants.append(" ".join([vendor, *words]))
        for kind in ENTITY_KIND_WORDS:
            variants.append(" ".join([*words, kind]))
            variants.extend(" ".join([vendor, *words, kind]) for vendor in ENTITY_VENDOR_WORDS)
    own = NameNormalizer.key(stripped)
    out: dict[str, str] = {}
    for v in variants:
        key = NameNormalizer.key(v)
        if key and key != own and key not in out:
            out[key] = v
    return list(out.values())
