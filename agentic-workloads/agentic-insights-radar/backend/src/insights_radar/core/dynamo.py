# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""DynamoDB query helpers shared by the repositories."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any, TypeVar

from insights_radar.core.errors import ValidationError

T = TypeVar("T")
# What a migration is told after each page: the key to resume from (None when it has finished). It
# answers whether to go on.
PageHook = Callable[[dict[str, Any] | None], bool]


# ---- item values and client cursors (the ops table) ------------------------------------


def _to_ddb(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _to_ddb(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_to_ddb(v) for v in value]
    return value


def _from_ddb(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _from_ddb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_from_ddb(v) for v in value]
    return value


from_ddb = _from_ddb  # plain Python values from a DynamoDB item, Decimals as int or float


def encode_cursor(key: dict[str, Any] | None) -> str | None:
    if not key:
        return None
    return base64.urlsafe_b64encode(json.dumps(_from_ddb(key), sort_keys=True).encode()).decode()


TABLE_KEYS = frozenset({"pk", "sk"})
INDEX_KEYS = frozenset({"pk", "sk", "gsi1pk", "gsi1sk"})


def decode_cursor(
    cursor: str | None,
    keys: frozenset[str] | None = None,
    partition: tuple[str, str] | None = None,
    sort_prefix: tuple[str, str] | None = None,
) -> dict[str, Any] | None:
    """A client cursor back into ``ExclusiveStartKey``.

    With ``keys`` it must hold exactly those key attributes, with ``partition`` (attribute, value) it
    must stay in the queried partition, and with ``sort_prefix`` (attribute, prefix) its sort key must
    stay inside the query's ``begins_with``, so a crafted cursor can neither start a page elsewhere
    nor reach DynamoDB malformed (an int where the key is a string, or a key outside the query's
    boundaries: both a 500).
    """
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (ValueError, json.JSONDecodeError, RecursionError) as err:
        raise ValidationError("cursor is invalid") from err
    # Every key attribute in both tables is a string: an int reached DynamoDB as a type mismatch.
    if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
        raise ValidationError("cursor is invalid")
    if keys is not None and set(data) != keys:
        raise ValidationError("cursor is invalid")
    if partition is not None and data.get(partition[0]) != partition[1]:
        raise ValidationError("cursor is invalid")
    if sort_prefix is not None and not str(data.get(sort_prefix[0], "")).startswith(sort_prefix[1]):
        raise ValidationError("cursor is invalid")
    return data


class Query:
    @staticmethod
    def all_items(table: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """Every item a query matches. One response stops at 1 MB, so a single call can silently drop
        the rest of a large partition."""
        items: list[dict[str, Any]] = []
        while True:
            res = table.query(**kwargs)
            items.extend(res.get("Items", []))
            if "LastEvaluatedKey" not in res:
                return items
            kwargs = {**kwargs, "ExclusiveStartKey": res["LastEvaluatedKey"]}

    @staticmethod
    def count(table: Any, **kwargs: Any) -> int:
        total = 0
        while True:
            res = table.query(Select="COUNT", **kwargs)
            total += int(res.get("Count", 0))
            if "LastEvaluatedKey" not in res:
                return total
            kwargs = {**kwargs, "ExclusiveStartKey": res["LastEvaluatedKey"]}


class MigrationLedger:
    """Where an unfinished data migration stopped, so the next deploy resumes it.

    The seed step used to run every migration from the start on every deploy: full scans of both
    tables each time, long enough on a large graph to exceed the seed timeout and fail every deploy,
    starting over the next time (B3-019). Each migration now records its ``LastEvaluatedKey`` after
    every page in the ops table, so one that ran out of time resumes where it stopped.

    There is deliberately no permanent "done" mark (CR3-01): every migration the seed runs is an
    idempotent re-key that the previous release can undo after a rollback (it writes the old keys,
    no listing items, the legacy tombstone item). CloudFormation never rolls an ops-table item back,
    so a done mark would skip the repair for good. A finished migration deletes its state instead, and
    the next deploy checks the stored keys again (P3-003). A state item an older build left marked
    ``done`` is ignored the same way.
    """

    def __init__(self, table: Any) -> None:
        self._t = table

    @staticmethod
    def _key(name: str) -> dict[str, str]:
        return {"pk": f"MIGRATION#{name}", "sk": "STATE"}

    def cursor(self, name: str) -> dict[str, Any] | None:
        """Where the migration stopped last time, or None to start from the beginning."""
        item = self._t.get_item(Key=self._key(name), ConsistentRead=True).get("Item") or {}
        cursor = item.get("cursor")
        return dict(cursor) if isinstance(cursor, dict) else None

    def _record(self, name: str, cursor: dict[str, Any] | None) -> None:
        if cursor is None:
            self._t.delete_item(Key=self._key(name))
        else:
            self._t.put_item(Item={**self._key(name), "kind": "migration", "cursor": cursor})

    def run(
        self,
        name: str,
        migrate: Callable[[dict[str, Any] | None, PageHook], T],
        keep_going: Callable[[], bool],
    ) -> T:
        """Run ``migrate(start, on_page)`` from where it last stopped. ``keep_going`` is asked after
        each page (the seed's remaining time), so a long migration stops cleanly with its place
        recorded rather than being killed half-way."""

        def on_page(next_key: dict[str, Any] | None) -> bool:
            self._record(name, next_key)
            return next_key is None or keep_going()

        return migrate(self.cursor(name), on_page)
