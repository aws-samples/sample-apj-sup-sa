# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Graph -> search index projector: the internal radar's sync-os runner.

Every change to a node writes a ``GraphChange`` vertex in the same openCypher query (the outbox), so
no change can commit without its record. Every minute the indexer drains the oldest changes: a node
that still exists is embedded and indexed again (drafts are removed instead, they are never searched),
a deleted one is removed. Several changes to one node in a batch cost one embedding. A node that
fails is recorded for ``Reindexer.failed`` and its change acknowledged, so one bad node never blocks
the queue behind it (the internal radar's poison-pill rule); every scheduled run then retries up to
``RETRY_BATCH`` of the recorded nodes, so a passing error heals without an operator.
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from insights_radar.core.errors import NotFoundError
from insights_radar.core.html import HtmlSanitizer
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.graph.repository import GraphRepository
from insights_radar.graph.search import Embedder, VectorIndex, embedder_fingerprint, embedding_input_digest

log = logging.getLogger(__name__)

DRAIN_BATCH = 200
# Batches drained in one run: the function runs every minute with a 15-minute timeout.
DRAIN_ROUNDS = 10
# A node written this long ago is searchable (the collection refreshes within seconds), so its settle can see
# every document its writes left (code review 64c647c #2).
SETTLE_AFTER = 120
# At least as many as one run's drain can write, so the checks cannot pile up faster than they are settled
# (code review 3286fc3 #1).
SETTLE_BATCH = DRAIN_ROUNDS * DRAIN_BATCH
# Seconds one run spends settling before it drains: a burst of checks (one search each) must not hold back
# the minute's new changes; what is left stays due for the next run (code review 1af13d3 #4).
SETTLE_SECONDS = 20
# Due nodes read from the graph, and settled with one search, at a time.
SETTLE_READ = 100
# Seconds after which a run starts no new drain round, so the round in hand, the retry and the backlog metric
# finish well inside the 15-minute timeout however large the backlog (code review 16ba76e #1).
DRAIN_SECONDS = 300
# Failed nodes retried by each scheduled run, after its drain: a passing error (throttling, a busy graph or
# collection) heals within minutes without an operator, as the stream indexer's retries did (code review
# 436ea04 #1), and a node that keeps failing costs one try a minute.
RETRY_BATCH = 50
# Seconds after which a run starts no new node: the drain's rounds, the retry after it and a reindex page each stop
# between nodes once it passes, so the run returns its cursor and acknowledges what it applied inside the 15-minute
# timeout even when every call is slow (a throttled collection retries each call). What is left waits for the next
# run or page (code review 91ec5f0 #1).
RUN_SECONDS = 540


class IndexLease:
    """One scheduled index run at a time (code review 6652653 #2): without reserved concurrency the next
    minute's run would drain the same changes again. A run that dies keeps the lease until it expires, the
    function's own timeout."""

    KEY: ClassVar[dict[str, str]] = {"pk": "INDEXLEASE", "sk": "run"}
    TTL = 900

    def __init__(self, ops_table: Any, now: Callable[[], float] = time.time) -> None:
        self._ops = ops_table
        self._now = now
        self._owner = uuid.uuid4().hex

    def acquire(self) -> bool:
        now = int(self._now())
        try:
            self._ops.put_item(
                Item={**self.KEY, "kind": "index_lease", "owner": self._owner, "until": now + self.TTL},
                ConditionExpression="attribute_not_exists(pk) OR #u < :now",
                ExpressionAttributeNames={"#u": "until"},
                ExpressionAttributeValues={":now": now},
            )
        except self._ops.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        except Exception:
            # Throttled or failing: taken as busy, so the run still reports its backlog and a manual reindex
            # is asked to call again (code review 73d990a #4).
            log.exception("could not take the index lease; this run only reports the backlog")
            # It may have committed with the response lost: released (only if this run's), so it does not hold
            # every run off until it expires (code review 83f5b97 #2).
            self.release()
            return False
        return True

    def release(self) -> None:
        """Never raises: a release that fails (throttling) must not lose the run's report; the lease then
        expires on its own (code review 16ba76e #4)."""
        try:
            self._ops.delete_item(
                Key=self.KEY,
                ConditionExpression="#o = :o",
                ExpressionAttributeNames={"#o": "owner"},
                ExpressionAttributeValues={":o": self._owner},
            )
        except self._ops.meta.client.exceptions.ConditionalCheckFailedException:
            pass
        except Exception:
            log.exception("could not release the index lease; it expires within %ss", self.TTL)


class IndexChecks:
    """The nodes whose search documents to settle once their writes are searchable: one ops-table item each,
    rewritten by every write so the wait restarts from the newest."""

    PK = "INDEXCHECK"

    def __init__(self, ops_table: Any, now: Callable[[], float] = time.time) -> None:
        self._ops = ops_table
        self._now = now

    def record(self, node_id: str) -> None:
        at = int(self._now())
        self._ops.put_item(Item={"pk": self.PK, "sk": node_id, "kind": "index_check", "at": at})

    def due(self, limit: int = SETTLE_BATCH) -> list[tuple[str, int]]:
        """Up to ``limit`` nodes last written ``SETTLE_AFTER`` seconds ago or more, with that time."""
        cutoff = int(self._now()) - SETTLE_AFTER
        out: list[tuple[str, int]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :p",
            "FilterExpression": "#at <= :c",
            "ExpressionAttributeNames": {"#at": "at"},
            "ExpressionAttributeValues": {":p": self.PK, ":c": cutoff},
        }
        # Paged to the end or to ``limit``: DynamoDB filters after its page limit, so one page of checks not yet
        # due must not hide the due ones behind it (code review 3286fc3 #1).
        while len(out) < limit:
            res = self._ops.query(**kwargs)
            out.extend((str(i["sk"]), int(i["at"])) for i in res.get("Items", []))
            if "LastEvaluatedKey" not in res:
                break
            kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]
        return out[:limit]

    def done(self, node_id: str, at: int) -> None:
        """Drop the check unless a newer write rewrote it meanwhile."""
        # Written again since: that write's own settle comes later.
        with contextlib.suppress(self._ops.meta.client.exceptions.ConditionalCheckFailedException):
            self._ops.delete_item(
                Key={"pk": self.PK, "sk": node_id},
                ConditionExpression="#at = :a",
                ExpressionAttributeNames={"#at": "at"},
                ExpressionAttributeValues={":a": at},
            )


@dataclass
class IndexReport:
    indexed: int = 0
    deleted: int = 0
    skipped: int = 0
    settled: int = 0
    # Of those indexed, how many reused their stored vector (the re-embed gate).
    reused: int = 0
    failed_ids: list[str] = field(default_factory=list)


class OutboxIndexer:
    def __init__(
        self,
        repo: GraphRepository,
        index: VectorIndex,
        embedder: Embedder,
        on_failure: Callable[[str], None] | None = None,
        checks: IndexChecks | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._index = index
        self._embedder = embedder
        # Vectors taken from the index rather than embedded again, since the indexer was made.
        self.embeddings_reused = 0
        self._checks = checks
        self._clock = clock
        # Told the id of every node that failed, so it is put back by the reindex rather than staying out of
        # search for good (CTR HC-074).
        self._on_failure = on_failure

    def index_node(self, node: Node) -> bool:
        """Put (or, for a draft, remove) one node's document; whether it was indexed."""
        if node.type is NodeType.CONTENT_DRAFT:
            self.remove(node.id)
            return False
        text = node.search_text
        fingerprint = embedder_fingerprint(self._embedder)
        digest = embedding_input_digest(text, fingerprint) if fingerprint else None
        # The internal radar's re-embed gate (its F-24): a change that leaves the search text alone (a link, a
        # privacy flip, a vote) reuses the stored vector instead of a Bedrock call. An index without the lookup
        # (a test double), or an embedder that does not name its settings, always embeds.
        lookup = getattr(self._index, "stored_vector", None)
        vector = lookup(node.id, digest) if lookup is not None and digest is not None else None
        if vector is None:
            vector = self._embedder.embed(text)
        else:
            self.embeddings_reused += 1
        # The check goes in before the write: a write that fails part way (the new document in, the older ones
        # not yet removed) still leaves its documents for the settle (code review 436ea04 #6).
        self._written(node.id)
        document = self.document(node)
        if digest is not None:
            document["embedding_input"] = digest
        self._index.put(node.id, vector, document)
        return True

    def remove(self, node_id: str) -> None:
        self._written(node_id)
        self._index.delete([node_id])

    def _written(self, node_id: str) -> None:
        if self._checks is not None:
            self._checks.record(node_id)

    def settle(self) -> int:
        """Settle the nodes written ``SETTLE_AFTER`` ago: the newest document stays for a node that is still
        searchable, none for one that is gone or a draft. How many were settled.

        Which nodes exist is read once per chunk: a node deleted while it runs can keep a document until
        its own delete change and check remove it, a stale hit that search drops anyway, since every hit is
        reloaded from the graph (code review 7b78851 #4, accepted)."""
        if self._checks is None:
            return 0
        # Oldest first within the slice ``due`` reads (it pages the checks in node-id order, so with more than
        # SETTLE_BATCH due the oldest may wait for a later run; code review bf98684 #2), and a chunk of nodes per
        # search: one search per node settled a few hundred a run while a drain can write 2,000, so the checks
        # piled up during a bulk import (code review d8b02af #1).
        due = sorted(self._checks.due(), key=lambda d: (d[1], d[0]))
        settled = 0
        stop = self._clock() + SETTLE_SECONDS
        for start in range(0, len(due), SETTLE_READ):
            if self._clock() >= stop:
                log.info("settle stopped after %ss; %d checks left for the next run", SETTLE_SECONDS, len(due) - start)
                break
            chunk = due[start : start + SETTLE_READ]
            try:
                # The graph is read a chunk at a time, so a run the time budget stops early has not loaded every
                # due node (code review ddb340c #4).
                alive = self._repo.get_many([n for n, _ in chunk], degrees=False)  # code review b95589b #5
                keeps = {
                    node_id: node_id in alive and alive[node_id].type is not NodeType.CONTENT_DRAFT
                    for node_id, _ in chunk
                }
                finished = self._index.settle_many(keeps, expired=lambda: self._clock() >= stop)
            except Exception:
                log.exception("could not settle the search documents of %d nodes", len(chunk))
                continue
            for node_id, at in chunk:
                if node_id in finished:  # the others had more documents than one page: their checks stay
                    self._checks.done(node_id, at)
                    settled += 1
        return settled

    @staticmethod
    def document(node: Node) -> dict[str, Any]:
        """The node's search document without its vector: the text BM25 ranks and the fields queries filter on."""
        doc: dict[str, Any] = {
            "type": node.type.value,
            "title": node.title,
            "aliases": list(node.aliases),
            "summary": node.summary,
            # Text, not markup: BM25 must not match the tags and links of an HTML description (code review 6652653 #4).
            "description": HtmlSanitizer.to_text(node.description),
            "concat_text": node.search_text,
            "private": node.private,
            "created_by": node.created_by,
            "created_at": node.created_at or None,
            "updated_at": node.updated_at or None,
        }
        if node.insight_kind:
            doc["insight_kind"] = node.insight_kind
        if node.module:
            doc["module"] = node.module
        return doc

    def drain(self, rounds: int = DRAIN_ROUNDS, batch: int = DRAIN_BATCH) -> IndexReport:
        report = IndexReport()
        try:
            report.settled = self.settle()
        except Exception:  # the drain itself must still run
            log.exception("could not settle the search documents")
        stop = self._clock() + DRAIN_SECONDS
        for _ in range(rounds):
            if self._clock() >= stop:
                log.info("drain stopped after %ss; the rest waits for the next run", DRAIN_SECONDS)
                break
            changes = self._repo.pending_changes(batch)
            if not changes:
                break
            # The newest change per node decides: a node created and deleted in one batch is only deleted.
            last: dict[str, str] = {}
            for change in changes:
                last[change["node_id"]] = change["op"]
            # A node whose failure could not be recorded keeps its changes: they are its only record, so the next
            # round or run tries it again (code review e91cf5d #3). So does every node the round did not reach once
            # its time ran out: the budget is checked between nodes too, as a round of slow calls could otherwise
            # run into the timeout before its acknowledgements (code review 91ec5f0 #1).
            kept: set[str] = set()
            nodes = list(last.items())
            for position, (node_id, op) in enumerate(nodes):
                if position and self._clock() >= stop:
                    log.info(
                        "drain stopped after %ss; %d nodes wait for the next run", DRAIN_SECONDS, len(nodes) - position
                    )
                    kept.update(n for n, _ in nodes[position:])
                    break
                if not self._apply(node_id, op, report):
                    kept.add(node_id)
            self._repo.ack_changes([c["cid"] for c in changes if c["node_id"] not in kept])
            # Kept changes are the oldest, so the next round would read and fail them again: the run ends here
            # and the next one, a minute on, tries them (code review 1af13d3 #3).
            if kept or len(changes) < batch:
                break
        return report

    def _apply(self, node_id: str, op: str, report: IndexReport) -> bool:
        """Apply the node's newest change; whether its changes may be acknowledged (it was applied, or its
        failure is recorded for the retry)."""
        try:
            if op == "delete":
                self.remove(node_id)
                report.deleted += 1
                return True
            # Without the edge counts: indexing reads only the node's own fields (code review b95589b #5).
            found = self._repo.get_many([node_id], degrees=False).get(node_id)
            if found is None:  # deleted since: its own delete change follows, or already went
                self.remove(node_id)
                report.deleted += 1
                return True
            node = found
            reused = self.embeddings_reused
            if self.index_node(node):
                report.indexed += 1
                report.reused += self.embeddings_reused - reused
            else:
                report.skipped += 1
            return True
        except Exception:
            log.exception("index failure for %s", node_id)
            report.failed_ids.append(node_id)
            if self._on_failure is None:
                # Acknowledged even so: kept pending, a node that keeps failing would fill every batch and stall the
                # queue behind it (code review d8c3a68 #4). The deployed indexer always records it (workers.py).
                return True
            try:
                self._on_failure(node_id)
            except Exception:
                log.exception("could not record the failed node %s; its changes stay pending", node_id)
                return False
            return True


class Reindexer:
    """Put graph nodes back in the search index, idempotently (CTR HC-106, HC-074): the nodes the indexer
    recorded as failed, or every node, a page at a time with a cursor to resume from."""

    FAILED_PK = "INDEXFAIL"

    def __init__(
        self,
        ops_table: Any,
        repo: GraphRepository,
        indexer: OutboxIndexer,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ops = ops_table
        self._repo = repo
        self._indexer = indexer
        self._clock = clock

    # Where the scheduled retry resumes: its own item, outside the INDEXFAIL partition it walks.
    CURSOR_KEY: ClassVar[dict[str, str]] = {"pk": "INDEXRETRY", "sk": "cursor"}

    def deadline(self, seconds: float = RUN_SECONDS) -> float:
        """The ``stop`` for :meth:`failed`, ``seconds`` from now on this reindexer's own clock, the one ``failed``
        checks it against (code review 89e99d0 #3)."""
        return self._clock() + seconds

    def record_failure(self, node_id: str) -> None:
        # Each record carries its own token, so a retry that read an older one never deletes it (code review
        # e91cf5d #5).
        self._ops.put_item(
            Item={"pk": self.FAILED_PK, "sk": node_id, "kind": "index_failure", "token": uuid.uuid4().hex}
        )

    def failed(
        self, limit: int | None = None, skip: frozenset[str] = frozenset(), stop: float | None = None
    ) -> dict[str, Any]:
        """Index again (or remove) the nodes recorded as failed; a node that fails again stays recorded for the
        next try. With ``limit`` (the scheduled retry) it takes the next ``limit`` records after where the last
        call stopped, wrapping round at the end, so records that keep failing never starve the ones behind them
        (code review e91cf5d #2). ``skip``: nodes this run's own drain just failed: the page stops before the
        first of them, so the next run retries it rather than this one, into the same throttling (code review
        6652653 #6, ddb340c #3). ``stop``: the run's deadline (``clock`` time); the page stops before the first node
        past it the same way (code review 91ec5f0 #1)."""
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :p",
            "ExpressionAttributeValues": {":p": self.FAILED_PK},
        }
        after: str | None = None
        if limit is not None:
            kwargs["Limit"] = limit
            # Read strongly: the last run wrote it a minute ago (code review 204a46b #3).
            after = self._ops.get_item(Key=self.CURSOR_KEY, ConsistentRead=True).get("Item", {}).get("after")
            if after:
                kwargs["ExclusiveStartKey"] = {"pk": self.FAILED_PK, "sk": after}
        res = self._ops.query(**kwargs)
        if limit is not None and after and not res.get("Items"):
            # A full page leaves a cursor even when nothing follows it: wrap round now rather than spend a run on
            # an empty page (code review bf98684 #7).
            after = None
            kwargs.pop("ExclusiveStartKey")
            res = self._ops.query(**kwargs)
        indexed, failed = 0, []
        tried = after
        held = False
        for item in res.get("Items", []):
            node_id = str(item["sk"])
            if node_id in skip and tried == after:
                # At the head of the page (before anything is retried): passed over, every such record, so nodes
                # that fail in every drain cannot hold the cursor in place for good (code review 8265409 #2).
                # Holding at the second of them would stall it the same way (code review 0ce1412 #7). The drain
                # has recorded their failures already.
                continue
            if node_id in skip:
                # The page stops here and the cursor stays before it, so the next run starts with this node
                # rather than after a whole lap of the records (code review ddb340c #3).
                held = True
                break
            if stop is not None and self._clock() >= stop:
                # Out of the run's time: the cursor stays before this node, as above (code review 91ec5f0 #1).
                held = True
                break
            tried = node_id
            done = self._retry(item)
            if done is None:
                failed.append(node_id)
            else:
                indexed += done
        more = held or bool(res.get("LastEvaluatedKey"))
        if limit is not None:
            # Moved on only once the page was tried: a run that dies part way retries the same page next time
            # (code review 1af13d3 #5).
            last = res.get("LastEvaluatedKey")
            after_now = tried if held else (str(last["sk"]) if last else None)
            if after_now:
                self._ops.put_item(Item={**self.CURSOR_KEY, "kind": "index_retry", "after": after_now})
            else:
                self._ops.delete_item(Key=self.CURSOR_KEY)
        return {"indexed": indexed, "failed": failed, "more": more}

    def failed_page(self, cursor: str | None = None, limit: int = 200, seconds: float = RUN_SECONDS) -> dict[str, Any]:
        """One page of a manual pass over the failed nodes, in id order from ``cursor`` (a node id; None: the
        start), with the cursor to pass next, None after the last page. Its own cursor, not the scheduled retry's:
        a pass ends after one lap, and a node that keeps failing is passed rather than retried forever (code
        review 36182c1 #1 #2). A page that runs past ``seconds`` ends early, with the cursor after the last node
        it tried (code review 91ec5f0 #1)."""
        stop = self._clock() + seconds
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :p",
            "ExpressionAttributeValues": {":p": self.FAILED_PK},
            "Limit": limit,
        }
        if cursor:
            kwargs["ExclusiveStartKey"] = {"pk": self.FAILED_PK, "sk": cursor}
        res = self._ops.query(**kwargs)
        indexed = 0
        failed: list[str] = []
        items = res.get("Items", [])
        for position, item in enumerate(items):
            if position and self._clock() >= stop:
                return {"indexed": indexed, "failed": failed, "cursor": str(items[position - 1]["sk"])}
            done = self._retry(item)
            if done is None:
                failed.append(str(item["sk"]))
            else:
                indexed += done
        last = res.get("LastEvaluatedKey")
        return {"indexed": indexed, "failed": failed, "cursor": str(last["sk"]) if last else None}

    def _retry(self, item: dict[str, Any]) -> int | None:
        """Index again (or remove) one recorded node and drop its record: how many were indexed, None when it
        failed again (its record stays)."""
        node_id = str(item["sk"])
        try:
            try:
                node = self._repo.get(node_id)
            except NotFoundError:
                # Deleted since, or the failure was the delete's own: its document goes now, or it would stay
                # searchable for good (code review 436ea04 #2).
                self._indexer.remove(node_id)
                done = 0
            else:
                done = int(self._indexer.index_node(node))
        except Exception:
            log.exception("reindex failed for %s", node_id)
            return None
        self._drop(item)
        return done

    def _drop(self, item: dict[str, Any]) -> None:
        """Delete a failure record that was retried, unless a newer failure of the node replaced it meanwhile."""
        token = item.get("token")
        condition: dict[str, Any] = (
            {"ConditionExpression": "#t = :t", "ExpressionAttributeValues": {":t": token}}
            if token is not None
            else {"ConditionExpression": "attribute_not_exists(#t)"}  # a record from before the tokens
        )
        with contextlib.suppress(self._ops.meta.client.exceptions.ConditionalCheckFailedException):
            self._ops.delete_item(
                Key={"pk": self.FAILED_PK, "sk": item["sk"]}, ExpressionAttributeNames={"#t": "token"}, **condition
            )

    def all(self, cursor: str | None = None, limit: int = 500, seconds: float = RUN_SECONDS) -> dict[str, Any]:
        """Index the next ``limit`` nodes after ``cursor`` (a node id, in id order). ``cursor`` in the result
        is where to resume, or None when every node has been put back. A page that runs past ``seconds`` ends
        early, with the cursor after the last node it tried (code review 91ec5f0 #1)."""
        stop = self._clock() + seconds
        ids = self._repo.node_ids(after=cursor or "", limit=limit)
        nodes = self._repo.get_many(ids, degrees=False)  # code review b95589b #5
        indexed = 0
        failed: list[str] = []
        for position, node_id in enumerate(ids):
            if position and self._clock() >= stop:
                return {"indexed": indexed, "failed": failed, "cursor": ids[position - 1]}
            node = nodes.get(node_id)
            if node is None:
                continue  # deleted between the two reads
            try:
                indexed += self._indexer.index_node(node)
            except Exception:
                log.exception("reindex failed for %s", node_id)
                failed.append(node_id)
                try:
                    self.record_failure(node_id)
                except Exception:  # the ops table refused it (throttled): logged, the page goes on (6a25c2f #3)
                    log.exception("could not record the failed reindex of %s", node_id)
        return {"indexed": indexed, "failed": failed, "cursor": ids[-1] if len(ids) == limit else None}
