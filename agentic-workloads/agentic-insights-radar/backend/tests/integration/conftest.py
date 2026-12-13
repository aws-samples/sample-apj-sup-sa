# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Every ops-table key an ``/agent/tools/*`` call touches must be one the tool gate's IAM grant allows
(infra ``AGENT_TOOLS_PARTITIONS``, ``AGENT_TOOLS_READS``, ``AGENT_TOOLS_APPENDS``, less ``AGENT_TOOLS_DENIED``).
Otherwise a tool passes here and fails as AccessDenied only in a deployed stack (code review leo-relevance r31 #4).
Each integration test that uses the ops table records the keys its tool calls touch and fails on one the grant
does not allow."""

from __future__ import annotations

import ast
import fnmatch
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from insights_radar.graph.repository import GraphRepository
from tests.integration import harness

_BACKEND_PY = Path(__file__).resolve().parents[3] / "infra" / "insights_radar_infra" / "backend.py"


def _grant_lists() -> dict[str, list[str]]:
    """The grant lists, read from the infra source (the backend does not import the infra package)."""
    tree = ast.parse(_BACKEND_PY.read_text("utf-8"))
    wanted = {
        "AGENT_TOOLS_PARTITIONS",
        "AGENT_TOOLS_QUEUES",
        "AGENT_TOOLS_READS",
        "AGENT_TOOLS_APPENDS",
        "AGENT_TOOLS_DENIED",
    }
    found: dict[str, list[str]] = {}
    for node in tree.body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None
        if isinstance(target, ast.Name) and target.id in wanted:
            found[target.id] = list(ast.literal_eval(node.value))
    assert set(found) == wanted, f"the tool gate lists are not all in {_BACKEND_PY}"
    return found


GRANT = _grant_lists()


def _allowed(op: str, key: str) -> bool:
    def match(patterns: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(key, p) for p in patterns)

    if match(GRANT["AGENT_TOOLS_DENIED"]):  # the explicit Deny wins over every Allow (code review r32 #1)
        return False
    if match(GRANT["AGENT_TOOLS_PARTITIONS"]):
        return True
    if match(GRANT["AGENT_TOOLS_QUEUES"]):  # GetItem, PutItem and UpdateItem; never DeleteItem
        return op != "delete"
    if op == "read":
        return match(GRANT["AGENT_TOOLS_READS"])
    if op == "append":
        return match(GRANT["AGENT_TOOLS_APPENDS"])
    return False


def _query_key(kw: dict[str, Any]) -> str | None:
    """The partition-key value of a query (pk, or an index's ...pk), from a condition object or a string."""
    cond = kw["KeyConditionExpression"]
    if not isinstance(cond, str):
        return _hash_value(cond)
    names = kw.get("ExpressionAttributeNames", {})
    for name, placeholder in re.findall(r"(#?\w+)\s*=\s*(:\w+)", cond):
        if names.get(name, name).endswith("pk"):
            return str(kw["ExpressionAttributeValues"][placeholder])
    return None


def _hash_value(condition: Any) -> str | None:
    """The partition-key value of a key condition object."""
    expr = condition.get_expression()
    left, *rest = expr["values"]
    if expr["operator"] == "=" and getattr(left, "name", "").endswith("pk"):
        return str(rest[0])
    for part in expr["values"]:
        if hasattr(part, "get_expression"):
            found = _hash_value(part)
            if found is not None:
                return found
    return None


@pytest.fixture(autouse=True)
def _tool_keys_are_granted(request: pytest.FixtureRequest) -> Iterator[None]:
    if "ops_table" not in request.fixturenames:
        yield
        return
    table = request.getfixturevalue("ops_table")
    seen: list[tuple[str, str, str]] = []

    def note(op: str, key: str | None, call: str) -> None:
        if harness.TOOL_CALL["active"] and (key is None or not _allowed(op, key)):
            seen.append((op, str(key), call))

    def wrap(name: str, op: str, key_of: Any) -> None:
        real = getattr(table, name)

        def recorded(*args: Any, **kwargs: Any) -> Any:
            put = name == "put_item" and "attribute_not_exists" in str(kwargs.get("ConditionExpression", ""))
            note("append" if put else op, key_of(kwargs), name)
            return real(*args, **kwargs)

        setattr(table, name, recorded)

    wrap("get_item", "read", lambda kw: kw["Key"]["pk"])
    wrap("query", "read", _query_key)
    wrap("put_item", "write", lambda kw: kw["Item"]["pk"])
    wrap("update_item", "write", lambda kw: kw["Key"]["pk"])
    wrap("delete_item", "delete", lambda kw: kw["Key"]["pk"])
    wrap("scan", "scan", lambda kw: None)  # the grant has no Scan at all
    # Batch writes are not checked key by key here, so a tool that uses them fails until they are (r32 #1).
    wrap("batch_writer", "batch", lambda kw: None)
    # GraphRepository.put_while_exists (votes, working-on marks) opens its own Table on the ops table, so the
    # wrappers above never see it: record its key here too (code review leo-np t1 #7).
    real_put = GraphRepository.put_while_exists

    def put_while_exists(self: GraphRepository, node_id: str, table_name: str, item: dict[str, Any]) -> None:
        if table_name == table.name:
            note("write", item["pk"], "put_while_exists")
        real_put(self, node_id, table_name, item)

    request.getfixturevalue("monkeypatch").setattr(GraphRepository, "put_while_exists", put_while_exists)
    yield
    assert not seen, f"tool calls touched ops-table keys the tool gate grant does not allow: {seen}"
