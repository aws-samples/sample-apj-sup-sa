# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""After an upgrade from 1.0: the graph the 1.0 table held is in Neptune and in the search index.

Runs only when ``AIR_E2E_UPGRADE_SEED`` names the JSON file the 1.0 seeding step wrote (the node ids
it created): ``{"orgs": {title: id}, "topic": id, "facts": [id], "private": id, "signal": id}``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from session import Api

SEED = os.environ.get("AIR_E2E_UPGRADE_SEED")
pytestmark = pytest.mark.skipif(not SEED, reason="not an upgraded deployment (AIR_E2E_UPGRADE_SEED unset)")


@pytest.fixture(scope="module")
def seed() -> dict[str, Any]:
    out: dict[str, Any] = json.loads(Path(str(SEED)).read_text())
    return out


def _ok(result: tuple[int, Any]) -> Any:
    status, body = result
    assert status == 200, (status, body)
    return body


def test_every_1_0_node_is_in_the_graph_with_its_edges(api: dict[str, Api], seed: dict[str, Any]) -> None:
    v = api["viewer"]
    for title, node_id in seed["orgs"].items():
        assert _ok(v.call("GET", f"/api/graph/nodes/{node_id}"))["title"] == title
    signal = _ok(v.call("GET", f"/api/graph/nodes/{seed['signal']}/neighbors", depth="1"))
    linked = {n["id"] for n in signal.get("nodes", [])}
    assert set(seed["facts"][:3]) <= linked  # the three supports edges came across
    for fact in seed["facts"]:
        _ok(v.call("GET", f"/api/graph/nodes/{fact}"))


def test_imported_nodes_are_searchable(api: dict[str, Api], seed: dict[str, Any]) -> None:
    # An imported fact, searched by its own title with entities filtered out: an entity named by the query is
    # read from its name key, bypassing the index, so only a non-entity hit proves the indexer took the import
    # (code review cdba815 #4).
    v = api["viewer"]
    fact = seed["facts"][0]
    title = _ok(v.call("GET", f"/api/graph/nodes/{fact}"))["title"]
    deadline = time.monotonic() + 300  # the indexer drains the outbox every minute
    while True:
        hits = _ok(v.call("POST", "/api/graph/search", {"query": title, "types": ["fact"], "limit": 10}))
        ids = [h.get("node", h)["id"] for h in hits["items"]]
        if fact in ids or time.monotonic() > deadline:
            break
        time.sleep(20)
    assert fact in ids


def test_a_private_1_0_fact_stays_hidden_from_viewers(api: dict[str, Api], seed: dict[str, Any]) -> None:
    v = api["viewer"]
    assert v.call("GET", f"/api/graph/nodes/{seed['private']}")[0] in (403, 404)
    hits = _ok(v.call("POST", "/api/graph/search", {"query": "Upgrade check private fact", "limit": 20}))
    assert seed["private"] not in [h.get("node", h)["id"] for h in hits["items"]]
