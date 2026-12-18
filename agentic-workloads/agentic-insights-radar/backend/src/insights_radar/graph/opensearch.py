# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The graph's search index on Amazon OpenSearch Serverless (a VECTORSEARCH collection), as the
internal radar keeps it: one document per node with its text for BM25 and its embedding for kNN.

Every request is signed with the function's role (SigV4, service ``aoss``); the collection's network
policy admits only the VPC endpoint, and its data access policy only the roles the stack names.

A vector search collection assigns document ids itself, so a node's documents are found by their
``node_id`` field: a write removes the node's earlier documents and indexes the new one, and a
query keeps the first hit per node. Writes become searchable after the collection's own refresh (a
few seconds); there is no ``refresh=wait_for`` on Serverless. So a document written just before
another write or a delete of the same node can be missed by that lookup: ``settle``, run by the
indexer once the refresh has passed, keeps only the node's newest document (``indexed_at``), or
none (code review 64c647c #2).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Sequence
from typing import Any
from urllib.parse import urlparse

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ConnectionError as BotoConnectionError
from botocore.exceptions import ConnectTimeoutError, EndpointConnectionError, HTTPClientError
from botocore.httpsession import URLLib3Session

from insights_radar.graph.search import DIMENSIONS, EMBED_MODEL, IndexUnavailableError, VectorHit

# Matched against the analysed text fields, as the internal radar does: a title hit counts most, a
# title phrase more again, and fuzziness finds "tariff" in "tariffs" without an n-gram analyser.
KEYWORD_FIELDS = ["title^3", "aliases^3", "summary^2", "description", "concat_text^2"]
_SOURCE = ["node_id", "type", "insight_kind", "indexed_at"]
# Throttling and transient errors are tried this many times in all, with jittered backoff (code review 3286fc3 #3).
ATTEMPTS = 4
_TRANSIENT = frozenset({429, 500, 502, 503, 504})


class SearchIndexError(RuntimeError):
    """The search collection refused or failed a request."""


class SearchIndexUnavailable(SearchIndexError, IndexUnavailableError):
    """The collection could not be reached, or failed transiently on every attempt."""


class OpenSearchIndex:
    def __init__(
        self,
        endpoint: str,
        index: str,
        region: str | None = None,
        session: Any | None = None,
        http: Any | None = None,
        sleep: Any = time.sleep,
        timeout: int = 20,
        attempts: int = ATTEMPTS,
    ) -> None:
        self._sleep = sleep
        self._attempts = max(1, attempts)  # at least one: the loop below sends before it reads a response
        parsed = urlparse(endpoint if "://" in endpoint else f"https://{endpoint}")
        self._host = parsed.netloc
        self._index = index
        self._session = session or boto3.Session()
        self._region = region or self._session.region_name
        self._http = http or URLLib3Session(timeout=timeout)

    # ---- transport -----------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        body: Any,
        ndjson: bool = False,
        retry_on: frozenset[int] = _TRANSIENT,
        retry_transport: bool = True,
    ) -> Any:
        """Send one signed request. A status in ``retry_on``, and with ``retry_transport`` a connection
        failure or timeout, is tried again up to the attempt limit (code review 72418f2 #2)."""
        data = ("\n".join(json.dumps(line) for line in body) + "\n").encode() if ndjson else json.dumps(body).encode()
        headers = {"Content-Type": "application/x-ndjson" if ndjson else "application/json", "Host": self._host}
        credentials = self._session.get_credentials()
        if credentials is None:
            raise SearchIndexError("no AWS credentials to sign the search request")
        for attempt in range(1, self._attempts + 1):  # pragma: no branch - the last attempt returns, raises or breaks
            # Signed afresh each attempt (the signature carries its time).
            request = AWSRequest(method=method, url=f"https://{self._host}{path}", data=data, headers=dict(headers))
            # Serverless requires the payload hash header on every request.
            request.headers["X-Amz-Content-SHA256"] = hashlib.sha256(data).hexdigest()
            SigV4Auth(credentials.get_frozen_credentials(), "aoss", self._region).add_auth(request)
            try:
                response = self._http.send(request.prepare())
            except (HTTPClientError, BotoConnectionError) as err:
                # botocore's connect errors are not HTTPClientError, and they too mean the collection is
                # unavailable (code review 89e99d0 #1). One that never connected sent nothing, so even a document
                # write is tried again.
                connected = not isinstance(err, (ConnectTimeoutError, EndpointConnectionError))
                if (connected and not retry_transport) or attempt == self._attempts:
                    raise SearchIndexUnavailable(f"search request failed: {type(err).__name__}") from err
                self._backoff(attempt)
                continue
            if response.status_code < 300:
                return json.loads(response.content) if response.content else None
            if response.status_code not in retry_on or attempt == self._attempts:
                break
            self._backoff(attempt)
        if response.status_code in _TRANSIENT:
            raise SearchIndexUnavailable(f"search request failed with status {response.status_code}")
        raise SearchIndexError(f"search request failed with status {response.status_code}")

    def _backoff(self, attempt: int) -> None:
        self._sleep(min(2.0, 0.1 * 2**attempt) * (0.5 + secrets.randbelow(1000) / 1000))

    # ---- writes --------------------------------------------------------------------

    def _doc_ids(self, node_ids: Sequence[str]) -> list[str]:
        if not node_ids:
            return []
        res = self._request(
            "POST",
            f"/{self._index}/_search",
            {"size": 10 * len(node_ids), "_source": False, "query": {"terms": {"node_id": list(node_ids)}}},
        )
        return [str(h["_id"]) for h in (res or {}).get("hits", {}).get("hits", [])]

    def delete(self, keys: Sequence[str]) -> None:
        keys = list(keys)
        for start in range(0, len(keys), 100):
            ids = self._doc_ids(keys[start : start + 100])
            if ids:
                self._bulk_delete(ids)

    def _bulk_delete(self, ids: Sequence[str]) -> None:
        res = self._request("POST", "/_bulk", [{"delete": {"_index": self._index, "_id": i}} for i in ids], True)
        if res and res.get("errors"):
            bad = [i for i in res.get("items", []) if i.get("delete", {}).get("status", 200) not in (200, 404)]
            if bad:
                raise SearchIndexError(f"{len(bad)} search documents could not be deleted")

    def put(self, key: str, vector: Sequence[float], metadata: dict[str, Any]) -> None:
        """Index one node: ``metadata`` is the document (``OutboxIndexer.document``) without the vector.

        The new document goes in first and the node's earlier ones are removed after, so a write that fails
        leaves the old document searchable rather than none (code review 3286fc3 #3)."""
        doc = {
            **metadata,
            "node_id": key,
            "embedding": list(vector),
            "embedding_model": EMBED_MODEL,
            "indexed_at": time.time_ns(),
        }
        # Retried only when refused (429): after a 5xx the document may be stored already, and a retry would
        # store a second one (code review 7b78851 #3); the indexer records the failure and retries the node.
        res = self._request("POST", f"/{self._index}/_doc", doc, retry_on=frozenset({429}), retry_transport=False)
        new_id = str((res or {}).get("_id", ""))
        older = [i for i in self._doc_ids([key]) if i != new_id]
        if older:
            self._bulk_delete(older)

    def stored_vector(self, key: str, embedding_input: str) -> list[float] | None:
        """The vector of a document of ``key`` embedded from ``embedding_input``, or None. A vector depends only
        on its model and text (both in the digest), so any such document's vector is the one a new embedding
        would give. A refused lookup is None: the indexer then embeds, as it did before this gate. An unreachable
        collection raises instead, since the write after it would fail the same way, and an embedding made for
        it would be wasted."""
        try:
            res = self._request(
                "POST",
                f"/{self._index}/_search",
                {
                    "size": 1,
                    "_source": ["embedding"],
                    "query": {
                        "bool": {"filter": [{"term": {"node_id": key}}, {"term": {"embedding_input": embedding_input}}]}
                    },
                },
            )
        except SearchIndexUnavailable:
            raise
        except SearchIndexError:
            return None
        for hit in (res or {}).get("hits", {}).get("hits", []):
            vector = (hit.get("_source") or {}).get("embedding")
            # The mapping's length, and numbers only (a bool is an int to isinstance): code review 4287d97f #7.
            if (
                isinstance(vector, list)
                and len(vector) == DIMENSIONS
                and all(isinstance(x, int | float) and not isinstance(x, bool) for x in vector)
            ):
                return [float(x) for x in vector]
        return None

    SETTLE_PAGE = 50
    # Documents one chunked settle reads: a node has one or two, so a chunk of 100 nodes fits.
    SETTLE_MANY_PAGE = 1000

    def settle(self, key: str, keep: bool) -> bool:
        """Leave the newest of ``key``'s documents (``keep``) or none: run once its writes are searchable.
        Whether that is done; False when the node had more documents than one page, so its check stays and the
        next run deletes more (code review e91cf5d #7)."""
        res = self._request(
            "POST",
            f"/{self._index}/_search",
            {
                "size": self.SETTLE_PAGE,
                "_source": ["indexed_at"],
                "query": {"term": {"node_id": key}},
                # Newest first, so the one kept is the newest of all, not just of this page.
                "sort": [{"indexed_at": {"order": "desc", "unmapped_type": "long"}}],
                "track_total_hits": True,
            },
        )
        hits = (res or {}).get("hits", {})
        found = [(int((h.get("_source") or {}).get("indexed_at") or 0), str(h["_id"])) for h in hits.get("hits", [])]
        newest_first = sorted(found, reverse=True)
        extra = [i for _, i in newest_first[1 if keep else 0 :]]
        if extra:
            self._bulk_delete(extra)
        total = hits.get("total", {})
        count = int(total.get("value", len(found)) if isinstance(total, dict) else total)
        return count <= len(found)

    def settle_many(self, keeps: dict[str, bool], expired: Callable[[], bool] = lambda: False) -> set[str]:
        """``settle`` for a chunk of nodes with one search and one bulk delete (code review d8b02af #1). When the
        chunk's documents fill more than a page, each node is settled on its own instead, until ``expired``:
        the keys not reached are not returned, so their checks stay (code review bf98684 #1)."""
        if not keeps:
            return set()
        res = self._request(
            "POST",
            f"/{self._index}/_search",
            {
                "size": self.SETTLE_MANY_PAGE,
                "_source": ["node_id", "indexed_at"],
                "query": {"terms": {"node_id": list(keeps)}},
                "sort": [{"indexed_at": {"order": "desc", "unmapped_type": "long"}}],
                "track_total_hits": True,
            },
        )
        hits = (res or {}).get("hits", {})
        found = hits.get("hits", [])
        total = hits.get("total", {})
        count = int(total.get("value", len(found)) if isinstance(total, dict) else total)
        if count > len(found):
            done: set[str] = set()
            for key, keep in keeps.items():
                if expired():
                    break
                if self.settle(key, keep):
                    done.add(key)
            return done
        by_node: dict[str, list[tuple[int, str]]] = {}
        for h in found:
            source = h.get("_source") or {}
            by_node.setdefault(str(source.get("node_id", "")), []).append(
                (int(source.get("indexed_at") or 0), str(h["_id"]))
            )
        extra: list[str] = []
        for key, keep in keeps.items():
            newest_first = sorted(by_node.get(key, []), reverse=True)
            extra += [i for _, i in newest_first[1 if keep else 0 :]]
        for start in range(0, len(extra), 500):
            self._bulk_delete(extra[start : start + 500])
        return set(keeps)

    # ---- reads ---------------------------------------------------------------------

    @staticmethod
    def _filters(filters: dict[str, Any] | None) -> list[dict[str, Any]]:
        """The ``HybridSearch.build_filters`` shape (``{"type": {"$in": [...]}, "insight_kind": {"$eq": k}}``), and
        ``{"updated_at": {"$gt": iso}}``."""
        out: list[dict[str, Any]] = []
        for field, cond in (filters or {}).items():
            if field == "updated_at" and isinstance(cond, dict) and set(cond) == {"$gt"}:
                # Topic watches: only records changed after the digest's last cut (``updated_at`` is a date).
                out.append({"range": {"updated_at": {"gt": cond["$gt"]}}})
                continue
            if field not in ("type", "insight_kind"):
                raise ValueError(f"cannot filter on {field}")
            if isinstance(cond, dict) and "$in" in cond:
                out.append({"terms": {field: list(cond["$in"])}})
            elif isinstance(cond, dict) and "$eq" in cond:
                out.append({"term": {field: cond["$eq"]}})
            else:
                out.append({"term": {field: cond}})
        return out

    @staticmethod
    def _hits(res: Any, top_k: int) -> list[VectorHit]:
        # One hit per node: the newest document's, so a node rewritten but not yet settled is ranked by its current
        # text rather than whichever of its documents scored first (code review 7605021 #3). Equal or missing
        # stamps keep the first (best-scored) one.
        best: dict[str, tuple[int, int, VectorHit]] = {}
        for rank, h in enumerate((res or {}).get("hits", {}).get("hits", [])):
            src = h.get("_source") or {}
            key = str(src.get("node_id", ""))
            if not key:
                continue
            stamp = int(src.get("indexed_at") or 0)
            if key in best and best[key][0] >= stamp:
                continue
            meta = {k: src[k] for k in ("type", "insight_kind") if src.get(k) is not None}
            first = best[key][1] if key in best else rank
            best[key] = (stamp, first, VectorHit(key, float(h.get("_score") or 0.0), meta))
        ordered = sorted(best.values(), key=lambda b: (-b[2].distance, b[1]))
        return [hit for _, _, hit in ordered][:top_k]

    @staticmethod
    def cosine(score: float) -> float:
        """A hit's score as the cosine similarity: for ``cosinesimil`` approximate k-NN, OpenSearch scores
        ``(2 - d) / 2`` with ``d = 1 - cosine``, so ``(1 + cosine) / 2``."""
        return 2.0 * score - 1.0

    def query(self, vector: Sequence[float], top_k: int, filters: dict[str, Any] | None) -> list[VectorHit]:
        """Nearest nodes by embedding. ``distance`` holds the similarity score (higher is nearer); only
        the order is used."""
        # Twice the documents: a node rewritten but not yet settled has two, and each took a slot of the k
        # (code review 92b0ff4 #3); _hits keeps one per node and trims to top_k.
        knn: dict[str, Any] = {"vector": list(vector), "k": top_k * 2}
        wanted = self._filters(filters)
        if wanted:
            # Inside the knn clause, so faiss filters while it searches: as an outer filter it would apply only
            # to the global top k and could leave a narrow filter with no hits (code review 64c647c #1).
            knn["filter"] = {"bool": {"filter": wanted}}
        body = {"size": top_k * 2, "_source": _SOURCE, "query": {"knn": {"embedding": knn}}}
        return self._hits(self._request("POST", f"/{self._index}/_search", body), top_k)

    def keyword(self, text: str, top_k: int, filters: dict[str, Any] | None) -> list[VectorHit]:
        """Best BM25 matches for ``text``."""
        body = {
            "size": top_k * 2,
            "_source": _SOURCE,
            "query": {
                "bool": {
                    "must": [
                        {
                            "multi_match": {
                                "query": text,
                                "fields": KEYWORD_FIELDS,
                                "type": "best_fields",
                                "fuzziness": "AUTO",
                                "prefix_length": 1,
                                "max_expansions": 50,
                            }
                        }
                    ],
                    "should": [{"match_phrase": {"title": {"query": text, "boost": 4}}}],
                    "filter": self._filters(filters),
                }
            },
        }
        return self._hits(self._request("POST", f"/{self._index}/_search", body), top_k)
