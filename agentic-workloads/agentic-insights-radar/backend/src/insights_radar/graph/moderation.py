# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Removing nodes people delete, including ones with more links than one request can take apart.

A delete loads every edge and bumps each neighbour's degree one UpdateItem at a time, inside the API
function's 29 s. Past ``MAX_DELETE_EDGES`` that would time out half-way, so such a node is queued
(``GRAPHDELETE`` items in the ops table) and the sweep prunes its edges a batch at a time before
deleting it: any evidence-writing module could otherwise make a visible entity undeletable through the
API by recording 501 pieces of evidence about it (B3-069).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from insights_radar.core.clock import Clock, iso, parse_iso
from insights_radar.core.dynamo import Query, from_ddb
from insights_radar.core.errors import ConflictError, NotFoundError, ValidationError
from insights_radar.graph.model import Node, node_type_of
from insights_radar.graph.registry import ENTITIES, Category, EdgeType, NodeType
from insights_radar.graph.repository import GraphRepository

log = logging.getLogger(__name__)

MAX_DELETE_EDGES = 500
# A merge moves each edge with its own write and then rewrites descriptions, names and keys, all within one API
# request: 500 sequential Neptune writes passed the API's 29 s and left the duplicate claimed (code review a30a66e
# #2). The route refuses past this before reading anything; the repository's round-trip budget decides whether
# an apply fits, and its preview says so (code review a5b165c #3).
MAX_MERGE_EDGES = MAX_DELETE_EDGES
QUEUE_PK = "GRAPHDELETE"
# The most created-entity ids one run's finalize looks at (the module runtime reports at most as many).
MAX_RUN_ORPHANS = 200
# How long after a run is finished one of its tool calls may still commit: the tool gate checks the run, then
# writes, and the API and tool functions' clocks may differ a little.
RUN_END_GRACE = timedelta(seconds=2)
# Seconds ``run_cleanup`` spends deleting, inside the AgentTools function's 29 s: once a call has started it may take
# up to its read timeout, and the audit row is written after the loop (code review of the cancel fix, round 3 #1).
CLEANUP_SECONDS = 15

_NODE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def run_entity_ids(value: Any) -> list[str]:
    """The entity ids a runtime report lists as created by the run: strings in the node id form whose type is an
    entity, without repeats, at most ``MAX_RUN_ORPHANS``. Anything else, or no list at all (a runtime from before
    the field), is no ids: nothing is removed."""
    if not isinstance(value, list):
        return []
    ids: list[str] = []
    for item in value[: MAX_RUN_ORPHANS * 2]:
        if isinstance(item, str) and _NODE_ID_RE.fullmatch(item) and item not in ids:
            try:
                entity = node_type_of(item) in ENTITIES
            except ValidationError:  # an unknown type prefix
                continue
            if entity:
                ids.append(item)
    return ids[:MAX_RUN_ORPHANS]


@dataclass(frozen=True, slots=True)
class Removal:
    edges_removed: int
    drafts_removed: int


def _log_held(node_id: str, err: ConflictError) -> None:
    """Why the sweep left a queued node for its next run. Only a merge's refusal names the merge (``into`` or
    ``from``): one from a busy graph says so, rather than sending an operator after a merge that is not there
    (code review 35f3d97 #4)."""
    details = err.details or {}
    if "into" in details or "from" in details:
        log.warning("queued node %s waits for a merge to finish: %s %s", node_id, err, details)
    else:
        log.warning("queued node %s is left for the next sweep: %s", node_id, err)


# The Sweep function stops at 120 s and runs other steps after the graph deletes: the deletes stop taking new
# work after this long, and what is left waits for the next run five minutes later (code review 9ea1209 #1).
SWEEP_SECONDS = 60.0
# An idea with more drafts than this is queued rather than removed within the request: each draft costs several
# round trips, and the API's request ends at 29 s (code review c71b334 #1).
MAX_SYNC_DRAFTS = 20


def _past(stop: float | None) -> bool:
    return stop is not None and time.monotonic() >= stop


class NodeRemoval:
    def __init__(
        self, graph: GraphRepository, insights: Any, s3: Any, bucket: str, ops_table: Any, clock: Clock
    ) -> None:
        self._graph = graph
        self._insights = insights
        self._s3 = s3
        self._bucket = bucket
        self._ops = ops_table
        self._clock = clock

    @classmethod
    def of(cls, ctx: Any) -> NodeRemoval:
        """From an application context (the API's or a worker's)."""
        return cls(ctx.graph, ctx.insights, ctx.s3, ctx.settings.assets_bucket, ctx.ops_table, ctx.clock)

    def _draft_key(self, node_id: str) -> str:
        return f"drafts/{node_id.split('/', 1)[1]}.md"

    def remove(self, node: Node) -> Removal:
        """Delete ``node`` with its edges, its votes and working-on marks, its markdown (a draft) and its
        drafts (an idea). The node must have at most ``MAX_DELETE_EDGES`` links."""
        # Collected before the delete takes the edges with it: a draft left behind is listed and
        # readable, and points at an idea that no longer exists. Every one of them: the default edge
        # page stopped at 200 (B3-075).
        # Flagged before anything is read: from here on no vote, mark or link (a new draft's HAS_DRAFT) can be written
        # to it, so the drafts read below are all of them and the purge below is the last one needed (code review
        # r61, r62).
        self._graph.mark_deleting(node.id)
        drafts = (
            [
                e.target
                # Consistent: a draft linked just before the flag must be seen (code review r63).
                for e in self._graph.edges(
                    node.id, direction="out", edge=EdgeType.HAS_DRAFT, limit=None, consistent=True
                )
            ]
            if node.type is NodeType.CONTENT_IDEA
            else []
        )
        # The drafts go first: a failure part way leaves the idea and the rest of its drafts in place, so the delete
        # can simply be asked again (code review r57). Votes and markdown go even when a draft node was already gone.
        removed = gone = 0
        for draft_id in drafts:
            with contextlib.suppress(NotFoundError):  # a dangling link: nothing to flag
                self._graph.mark_deleting(draft_id)  # no new vote on it from here on (code review r61)
            self._forget_draft(draft_id)
            try:
                removed += self._graph.delete(draft_id)
                gone += 1
            except NotFoundError:  # a dangling link to a draft already gone; the idea's delete takes the link
                pass
        # The node's own votes, working-on marks (with emails) and markdown go before the node too: once the node is
        # gone a retry finds nothing to remove, so a failure after it would leave them for good (code review r58).
        self._insights.purge(node.id)
        if node.type is NodeType.CONTENT_DRAFT:  # the markdown lives in S3 under the id-derived key
            self._s3.delete_object(Bucket=self._bucket, Key=self._draft_key(node.id))
        # Votes and working-on marks are written only while the node exists and is not flagged (put_while_exists),
        # so the purge above is the last one needed (code review r59, r60, r61).
        removed += self._graph.delete(node.id)
        return Removal(removed, gone)

    def _forget_draft(self, draft_id: str) -> None:
        self._insights.purge(draft_id)
        self._s3.delete_object(Bucket=self._bucket, Key=self._draft_key(draft_id))

    def queue(self, node: Node, actor: str) -> None:
        # Flagged now, not at the final remove: while the sweep takes it apart, no new link, vote or mark (with an
        # email) is written to a node already on its way out (code review r63). Queued first: a queue write that
        # failed after the flag left a node that took no link and that no sweep would ever remove (code review
        # a30a66e #5). A flag the graph refuses takes the queue item back out, so the refused delete stays refused.
        # Only a definite refusal does: a timed-out flag write may have committed, and then the item must stay for
        # the sweep. An item queued before this call (say by a module's discard) stays too (code review 9129496 #1).
        # Created only if none exists, and taken back only while it still carries this call's claim: a read first
        # could miss a fresh item, and an enqueue landing meanwhile must keep its item (code review 2e69df0 #1).
        key = {"pk": QUEUE_PK, "sk": node.id}
        claim: str | None = secrets.token_hex(8)
        try:
            self.enqueue(node, actor, claim=claim)
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            claim = None  # queued already: that item stays whatever happens below
        try:
            self._graph.mark_deleting(node.id)
        except (ConflictError, NotFoundError) as refused:
            if claim:
                try:
                    self._ops.delete_item(
                        Key=key,
                        ConditionExpression="#t = :t",
                        ExpressionAttributeNames={"#t": "claim"},
                        ExpressionAttributeValues={":t": claim},
                    )
                except Exception as err:  # the refusal is what the caller must see (code review 9129496 #3)
                    code = getattr(err, "response", {}).get("Error", {}).get("Code")
                    if code != "ConditionalCheckFailedException":  # rewritten meanwhile: it stays, as it should
                        log.warning("could not take back the queue item of %s after its flag was refused", node.id)
            raise refused
        if claim is None:
            self._take_over(key, node, actor)

    def _take_over(self, key: dict[str, str], node: Node, actor: str) -> None:
        """An item queued before this call, once this call's flag held. It names this requester for the sweep's
        final audit (code review a5b165c #5), and drops the other caller's claim, so that caller's rollback can no
        longer take the item out from under this flag (code review 8912fa0 #1). An item taken back meanwhile is
        written again in full, as a flagged node must stay queued; one that went with its node (swept) is not, as
        nothing is left to queue. No bare item is ever made (code review 8912fa0 #3, 35f3d97 #3, 9ea1209 #4)."""
        try:
            self._ops.update_item(
                Key=key,
                UpdateExpression="SET requested_by = :b, requested_at = :a REMOVE #c",
                ConditionExpression="attribute_exists(sk)",
                ExpressionAttributeNames={"#c": "claim"},
                ExpressionAttributeValues={":b": actor, ":a": iso(self._clock.now())},
            )
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            if self._graph.is_deleting(node.id):  # still flagged: queued again
                try:
                    self.enqueue(node, actor)
                except ConflictError:  # the item kept changing: written outright, so it is there (c71b334 #5)
                    self._ops.put_item(Item=self._item(node, actor))
            # else it went with its node: nothing is left to queue

    def _item(self, node: Node, actor: str) -> dict[str, Any]:
        return {
            "pk": QUEUE_PK,
            "sk": node.id,
            "kind": "graph_delete",
            "requested_by": actor,
            "requested_at": iso(self._clock.now()),
            "type": node.type.value,
            "title": node.title[:200],
        }

    def enqueue(self, node: Node, actor: str, *, claim: str | None = None) -> None:
        """Only the queue item, with no graph write: for a caller the graph just refused, where a flag would fail
        too (code review bf98684 #5). The sweep's ``remove`` flags the node before it takes it apart. With a
        ``claim`` the item is written only if none exists (ConditionalCheckFailedException otherwise); without
        one, an item there already is kept as it is."""
        item = self._item(node, actor)
        if claim:
            self._ops.put_item(Item={**item, "claim": claim}, ConditionExpression="attribute_not_exists(sk)")
            return
        # An item there already is not replaced: that would drop the sweep's record of a delete it has finished
        # (``removed``) and who asked for it (code review 35f3d97 #2). One still carrying another call's claim
        # (that call's flag not yet held) is taken over instead, so that call's rollback leaves it queued
        # (code review 2e69df0 #1).
        # An item that goes between the two writes (another call's rollback, or a sweep) is written again, so
        # the call returns with an item there (code review 9ea1209 #3).
        key = {"pk": QUEUE_PK, "sk": node.id}
        for _ in range(3):
            try:
                self._ops.put_item(Item=item, ConditionExpression="attribute_not_exists(sk)")
                return
            except ClientError as err:
                if err.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
            try:
                self._ops.update_item(
                    Key=key,
                    UpdateExpression="SET requested_by = :b, requested_at = :a REMOVE #c",
                    ConditionExpression="attribute_exists(#c)",
                    ExpressionAttributeNames={"#c": "claim"},
                    ExpressionAttributeValues={":b": actor, ":a": item["requested_at"]},
                )
                return
            except ClientError as again:
                if again.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
            if "Item" in self._ops.get_item(Key=key, ConsistentRead=True):
                return  # there, with no claim: kept as it is
        raise ConflictError("the delete queue item kept changing; retry")

    def sweep(self, audit: Any = None, *, seconds: float = SWEEP_SECONDS) -> int:
        """Take one batch of edges off each queued node, and delete the ones now small enough. Returns
        how many nodes were deleted. One node that cannot be swept is logged and left queued for the next
        sweep; it never holds up the rest of the queue (code review r56, r58). It takes no new work after
        ``seconds``: the rest waits for the next sweep (code review 9ea1209 #1)."""
        done = 0
        stop = time.monotonic() + seconds
        for item in Query.all_items(
            self._ops, KeyConditionExpression="pk = :p", ExpressionAttributeValues={":p": QUEUE_PK}
        ):
            if _past(stop):
                log.info("graph delete sweep out of time; queued node %s and later ones wait", item.get("sk"))
                break
            try:
                done += self._sweep_one(item, audit, stop)
            except Exception:  # any failure: this node stays queued, the others go on
                log.exception("could not sweep queued node %s", item.get("sk"))
        return done

    def _sweep_one(self, item: dict[str, Any], audit: Any, stop: float | None = None) -> int:
        node_id = str(item["sk"])
        try:
            node = self._graph.get(node_id)
        except NotFoundError:  # gone: by an earlier sweep whose audit or queue delete failed, a merge, or by hand
            # Whatever it left behind goes too, so the queue item is the last chance to clean up (code review r60).
            if item.get("type") == NodeType.CONTENT_DRAFT.value:
                self._forget_draft(node_id)
            else:
                self._insights.purge(node_id)
            if audit is not None:
                removed = item.get("removed")
                # A deletion an earlier sweep made but could not audit is audited now, with what it removed; any other
                # gone node gets its own action, since the sweep did not delete it (code review r60, r61).
                audit.record_actor(
                    "system:sweep",
                    "",
                    "graph.delete" if isinstance(removed, dict) else "graph.delete_dequeued",
                    node_id,
                    {
                        "requested_by": item.get("requested_by"),
                        **(
                            from_ddb(removed)
                            if isinstance(removed, dict)
                            else {"type": item.get("type"), "title": item.get("title")}
                        ),
                        "queued": True,
                    },
                )
            self._ops.delete_item(Key={"pk": QUEUE_PK, "sk": node_id})
            return 0
        took = False
        if node.degree > MAX_DELETE_EDGES:
            # Flagged before the first prune: one queued with enqueue alone takes no new link, vote or mark while
            # the sweeps take it apart (code review b95589b #3).
            if not self._flag(node_id):
                return 0
            if node.type is NodeType.CONTENT_IDEA:
                self._take_drafts(node_id, item, audit, stop)
                took = True  # one draft batch per sweep (code review 6de11ef #3)
            else:
                self._graph.prune(node_id, MAX_DELETE_EDGES, stop=stop)
            node = self._graph.get(node_id)
        if node.degree > MAX_DELETE_EDGES or _past(stop):
            return 0  # the next sweep takes the next batch
        if node.type is NodeType.CONTENT_IDEA and self.has_drafts(node_id):
            # Its drafts go through the budgeted batch, not remove()'s unbudgeted loop; the idea itself goes on
            # a later sweep, once they are gone (code review c71b334 #1). Flagged first, so it takes no new draft,
            # vote or mark meanwhile (code review 83214ad #3).
            if not took and self._flag(node_id):  # a draft that fails is tried once a sweep (6de11ef #3)
                self._take_drafts(node_id, item, audit, stop)
            return 0
        try:
            removal = self.remove(node)
        except ConflictError as err:  # the same warning as the busy path above (code review 796c837 #5)
            _log_held(node_id, err)
            return 0
        done = {
            "type": node.type.value,
            "title": node.title[:200],
            "edges_removed": removal.edges_removed,
            "drafts_removed": removal.drafts_removed,
        }
        # Kept on the queue item until the audit is written: if the audit fails, the next sweep finds the node gone
        # and audits this deletion from it (code review r61).
        try:
            self._ops.update_item(
                Key={"pk": QUEUE_PK, "sk": node_id},
                UpdateExpression="SET removed = :d",
                ConditionExpression="attribute_exists(pk)",  # never recreate a queue item cleared meanwhile (r62)
                ExpressionAttributeValues={":d": done},
            )
        except ClientError as err:
            if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise  # dequeued by someone else meanwhile: the deletion is still audited below
        # Audited before the queue item goes: a failed audit write leaves the item queued (code review r59).
        if audit is not None:
            audit.record_actor(
                "system:sweep",
                "",
                "graph.delete",
                node_id,
                {"requested_by": item.get("requested_by"), **done, "queued": True},
            )
        self._ops.delete_item(Key={"pk": QUEUE_PK, "sk": node_id})
        return 1

    def _flag(self, node_id: str) -> bool:
        """Flag a queued node as being deleted before the sweep takes it apart; False when it cannot be now."""
        try:
            self._graph.mark_deleting(node_id)
        except ConflictError as err:
            # A merge stopped part way holds it: said, so an operator reruns the merge (code review e323cd1 #2).
            _log_held(node_id, err)
            return False
        except NotFoundError:  # it just went: the next sweep cleans up after it
            return False
        return True

    def has_drafts(self, node_id: str, more_than: int = 0) -> bool:
        """Whether the idea has more than ``more_than`` drafts (a bounded read)."""
        found = self._graph.edges(node_id, direction="out", edge=EdgeType.HAS_DRAFT, limit=more_than + 1)
        return len(list(found)) > more_than

    def _take_drafts(self, node_id: str, item: dict[str, Any], audit: Any, stop: float | None = None) -> None:
        """One batch of a large idea: its drafts go with it, not left behind by a prune that took their HAS_DRAFT
        links. When no draft is left, or only links to gone drafts whose cleanup keeps failing, its other links
        are pruned like any node's (code review r53, r58), so the idea still comes down to a size remove takes."""
        drafts = list(self._graph.edges(node_id, direction="out", edge=EdgeType.HAS_DRAFT, limit=MAX_DELETE_EDGES))
        stuck: set[str] = set()
        failed: set[str] = set()  # live drafts whose remove failed (code review 13fe7df #2)
        for e in drafts:
            if _past(stop):  # the drafts left wait for the next sweep (code review 9ea1209 #1)
                return
            try:
                draft = self._graph.get(e.target)
            except NotFoundError:  # a dangling link: no reason to stop the sweep
                try:
                    self._forget_draft(e.target)  # its votes and markdown, which outlive the node otherwise
                except Exception:  # one bad draft must not hold up every queued delete (code review r56)
                    log.exception("could not forget gone draft %s", e.target)
                    stuck.add(e.target)  # its link stays, so the next sweep tries again (code review r57)
                    continue
                self._graph.unlink(e.source, e.type, e.target)
                continue
            try:
                self.remove(draft)
            except Exception as err:  # one draft that cannot go must not hold up the rest (code review a7aa2f8 #5)
                try:
                    self._graph.get(draft.id)
                except NotFoundError:  # its delete committed before the error: audited below (code review 13fe7df #3)
                    pass
                except Exception:  # the remove's error is the one logged (code review 02686e3 #6)
                    log.error("could not remove draft %s of queued idea %s", draft.id, node_id, exc_info=err)
                    failed.add(draft.id)
                    continue
                else:
                    log.error("could not remove draft %s of queued idea %s", draft.id, node_id, exc_info=err)
                    failed.add(draft.id)
                    continue
            if audit is not None:  # each draft that goes ahead of its idea is audited (code review r54)
                audit.record_actor(
                    "system:sweep",
                    "",
                    "graph.delete",
                    draft.id,
                    {
                        "requested_by": item.get("requested_by"),
                        "type": draft.type.value,
                        "title": draft.title[:200],
                        "with_idea": node_id,
                    },
                )
        if failed:  # the idea waits for them; nothing is pruned around a live draft (code review 13fe7df #2)
            log.warning("queued idea %s: %d drafts could not be removed", node_id, len(failed))
        elif stuck and len(stuck) == len(drafts):  # only gone drafts whose cleanup keeps failing are left
            if len(drafts) < MAX_DELETE_EDGES:  # all of its draft links were read: prune around them (code review r60)
                self._graph.prune(node_id, MAX_DELETE_EDGES, keep=EdgeType.HAS_DRAFT, kept=len(stuck), stop=stop)
            else:  # a full page of stuck drafts: nothing safe to prune this sweep
                log.warning("queued idea %s: %d gone drafts cannot be cleaned up", node_id, len(stuck))
        elif not drafts:  # no drafts left: its other links are pruned like any node's (code review r53), except a
            # draft linked since the read, which must not lose its idea (code review r61)
            self._graph.prune(node_id, MAX_DELETE_EDGES, keep=EdgeType.HAS_DRAFT, stop=stop)


class RunOrphans:
    """Entities a module run created and left with no link, removed when a run that ended early is finalized
    (Daily check 2026-11-10). A run stopped by its budget, cancelled or failed between ``kg_upsert_entity``
    and the evidence or link that would connect the entity left a node with no edges, which is what the admin
    "Graph hygiene" view lists as an orphan (``GraphRepository.entity_hygiene``). A run that finished keeps what
    it created (``ModuleService._remove_orphans``).

    Only a node that is still there, is an entity, was written by this module (``created_by`` is the module's
    actor), was created no earlier than the run started and still has no link in or out is deleted, with its
    ``K#<type>#<name_key>`` name key (so the name can be created again), by ``GraphRepository.delete_if_unlinked``:
    one conditional transaction, so a link written at the same moment wins over the delete. One gap is left: another
    module's ``kg_upsert_entity`` of the same name returns this entity without linking it, and if that module's
    evidence is written before the delete and linked after it, the evidence is left unlinked instead.
    A new entity has no
    votes, marks or drafts to remove, and the stream takes it out of the search index. Every failure is logged
    and skipped: the cleanup never fails the finalize."""

    def __init__(self, graph: GraphRepository, audit: Any) -> None:
        self._graph = graph
        self._audit = audit

    @classmethod
    def of(cls, ctx: Any) -> RunOrphans:
        return cls(ctx.graph, ctx.audit)

    @staticmethod
    def removable(node: Node, actor: str, since: datetime, until: datetime | None = None) -> bool:
        if node.category is not Category.ENTITY or node.degree != 0 or node.created_by != actor:
            return False
        try:
            created = parse_iso(node.created_at)
            return created >= since and (until is None or created <= until + RUN_END_GRACE)
        except ValueError:  # no creation time to compare: not provably this run's, so kept
            return False

    def remove(
        self,
        module: str,
        actor: str,
        run_id: str,
        since: str,
        node_ids: Sequence[str],
        until: str | None = None,
        audit_actor: str = "system:finalize",
        deadline: float | None = None,
    ) -> list[str]:
        """Delete the run's own unlinked entities among ``node_ids`` (created from ``since``, and no later than
        ``until`` plus ``RUN_END_GRACE`` when given); returns the ids deleted."""
        start, end = parse_iso(since), (parse_iso(until) if until else None)
        removed: list[dict[str, str]] = []
        kept = 0
        for node_id in list(dict.fromkeys(node_ids))[:MAX_RUN_ORPHANS]:
            if deadline is not None and time.monotonic() > deadline:
                log.warning("run %s: removing its unlinked entities ran out of time; the rest stay", run_id)
                break
            try:
                node = self._graph.get(node_id)
                if not self.removable(node, actor, start, end):
                    kept += 1
                    continue
                if not self._graph.delete_if_unlinked(node):  # linked since the read: it is in use
                    kept += 1
                    continue
            except NotFoundError:
                continue  # deleted or merged away already
            except Exception:
                log.exception("could not remove run %s's unlinked entity %s", run_id, node_id)
                continue
            removed.append({"id": node.id, "type": node.type.value, "title": node.title[:200]})
            if deadline is not None:
                # Under a deadline the function may be stopped part way, so each delete is audited as it happens
                # rather than in one row after the loop (code review of the cancel fix, round 4 #2).
                self._audit_removed(audit_actor, module, run_id, removed[-1:], None)
        if removed:
            log.info(
                json.dumps(
                    {
                        "event": "run_orphans_removed",
                        "module": module,
                        "run_id": run_id,
                        "removed": [r["id"] for r in removed],
                        "kept": kept,
                    }
                )
            )
            if deadline is None:
                self._audit_removed(audit_actor, module, run_id, removed, kept)
        return [r["id"] for r in removed]

    def _audit_removed(
        self, audit_actor: str, module: str, run_id: str, removed: list[dict[str, str]], kept: int | None
    ) -> None:
        """``kept`` is the run's total, so a per-delete row (``None``) leaves it out (cancel fix round 5 #3)."""
        details: dict[str, Any] = {"module": module, "run_id": run_id, "removed": removed}
        if kept is not None:
            details["kept"] = kept
        try:
            self._audit.record_actor(audit_actor, "", "graph.delete_run_orphans", f"{module}/{run_id}", details)
        except Exception:
            log.exception("audit write failed for run %s's removed entities", run_id)
