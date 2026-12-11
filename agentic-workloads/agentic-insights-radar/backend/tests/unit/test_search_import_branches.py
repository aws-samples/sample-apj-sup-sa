# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Branches of the indexer, the OpenSearch client and the 1.0 import that the integration tests do not reach."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from insights_radar.graph.indexer import OutboxIndexer
from insights_radar.graph.legacy import LegacyGraphImport
from insights_radar.graph.opensearch import OpenSearchIndex


class _Session:
    region_name = "us-east-1"


def _index() -> OpenSearchIndex:
    return OpenSearchIndex("https://example.us-east-1.aoss.amazonaws.com", "graph", session=_Session(), http=object())


def test_drain_runs_when_settling_itself_fails(caplog: pytest.LogCaptureFixture) -> None:
    class _Repo:
        reads = 0

        def pending_changes(self, batch: int) -> list[Any]:
            self.reads += 1
            return []

    repo = _Repo()
    ix = OutboxIndexer(repo, index=None, embedder=None)  # type: ignore[arg-type]

    def broken() -> int:
        raise RuntimeError("checks table down")

    ix.settle = broken  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="insights_radar.graph.indexer"):
        report = ix.drain()
    assert report.settled == 0
    assert repo.reads == 1  # the outbox was still read after settling failed, and an empty batch ends the drain
    assert "could not settle the search documents" in caplog.text


def test_settle_many_keeps_the_check_of_a_node_not_settled_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    idx = _index()
    # More documents than one page: each node is settled on its own.
    monkeypatch.setattr(idx, "_request", lambda *a, **k: {"hits": {"hits": [], "total": {"value": 5000}}})
    monkeypatch.setattr(idx, "settle", lambda key, keep: key == "topic/done")
    assert idx.settle_many({"topic/done": True, "topic/more": True}) == {"topic/done"}


def test_hits_skip_a_document_without_a_node_id() -> None:
    res = {"hits": {"hits": [{"_score": 2.0, "_source": {}}, {"_score": 1.0, "_source": {"node_id": "topic/1"}}]}}
    assert [h.key for h in OpenSearchIndex._hits(res, 5)] == ["topic/1"]


def test_finishing_one_import_keeps_the_delete_marks_while_another_is_pending() -> None:
    calls: list[str] = []

    class _Cypher:
        def run(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            calls.append(query)
            return [{"ok": 1}] if "pending = true" in query else []

    LegacyGraphImport(table=None, cypher=_Cypher()).mark_finished("old-graph")  # type: ignore[arg-type]
    assert len(calls) == 2  # the marker update and the pending check; nothing cleared
