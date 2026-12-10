# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The graph's openCypher on a local engine, for tests.

Deployments run the repository's queries on Amazon Neptune unchanged (``graph.cypher.NeptuneCypher``).
Tests run the same queries on a local Neo4j over Bolt with two rewrites, because Neptune's
user-defined vertex id is not part of openCypher:

* `` `~id` `` becomes the property ``uid``, kept unique by a constraint on ``(:V {uid})`` and on each
  relationship type's ``uid``. Every vertex the repository creates carries the label ``V``;
* a uniqueness violation becomes ``DuplicateId``, like Neptune's constraint violation on a taken id.

Set ``AIR_TEST_BOLT_URL`` (default ``bolt://127.0.0.1:17687``) and ``AIR_TEST_BOLT_PASSWORD``, or put
``NEO4J_AUTH=neo4j/<password>`` in the file named by ``AIR_TEST_BOLT_ENV``. Without either, the graph
tests are skipped rather than failing.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from insights_radar.graph.cypher import DuplicateId
from insights_radar.graph.registry import EdgeType

_ID = re.compile(r"`~id`")


def bolt_settings() -> tuple[str, str] | None:
    url = os.environ.get("AIR_TEST_BOLT_URL", "bolt://127.0.0.1:17687")
    password = os.environ.get("AIR_TEST_BOLT_PASSWORD")
    env_file = os.environ.get("AIR_TEST_BOLT_ENV")
    if not password and env_file and Path(env_file).is_file():
        for line in Path(env_file).read_text().splitlines():
            if line.startswith("NEO4J_AUTH=neo4j/"):
                password = line.split("/", 1)[1].strip()
    if not password:
        return None
    return url, password


class LocalCypher:
    """A ``CypherClient`` over Bolt. ``reset`` empties the graph between tests."""

    def __init__(self, url: str, password: str) -> None:
        from neo4j import GraphDatabase

        self._driver = GraphDatabase.driver(url, auth=("neo4j", password), notifications_min_severity="OFF")
        self.queries: list[str] = []
        with self._driver.session() as s:
            s.run("CREATE CONSTRAINT v_uid IF NOT EXISTS FOR (v:V) REQUIRE v.uid IS UNIQUE").consume()
            # Neptune's edge ids are unique across the graph; Neo4j keeps them unique per relationship type,
            # which is the same here because the type is part of the id.
            for i, edge in enumerate(EdgeType):
                s.run(
                    f"CREATE CONSTRAINT e_uid_{i} IF NOT EXISTS FOR ()-[r:`{edge.value}`]-() REQUIRE r.uid IS UNIQUE"
                ).consume()
            s.run("CREATE INDEX node_id IF NOT EXISTS FOR (n:Node) ON (n.id)").consume()

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from neo4j.exceptions import ConstraintError

        self.queries.append(query)
        local = _ID.sub("uid", query)
        try:
            with self._driver.session() as s:
                return [dict(r) for r in s.run(local, params or {})]
        except ConstraintError as err:
            raise DuplicateId(str(err)) from err

    def reset(self) -> None:
        with self._driver.session() as s:
            s.run("MATCH (n) DETACH DELETE n").consume()
        self.queries.clear()

    def close(self) -> None:
        self._driver.close()
