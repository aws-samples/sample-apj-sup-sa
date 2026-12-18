# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Append-only audit log of every mutation (who, what, target, when).

Rows live in the ops table partitioned by UTC day (``AUDIT#<yyyy-mm-dd>``) so a day's activity
is one query; details are size-capped and never contain secrets or document content.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
from typing import Any

from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from insights_radar.core.clock import Clock, SystemClock, iso
from insights_radar.core.dynamo import TABLE_KEYS, decode_cursor, encode_cursor
from insights_radar.core.errors import ValidationError
from insights_radar.core.ids import IdGenerator
from insights_radar.identity.principal import Principal

DETAILS_MAX = 2000
AUDIT_TTL_DAYS = 400
_LIST_MAX = 10
_STRING_MAX = 200
# The second pass's clip: a row of a few fields whose strings JSON escapes six-fold (non-ASCII) still fits, so the
# proposer and the like survive a reader's long names and hosts (code review 7709facb L1).
_STRING_MAX_TIGHT = 60
# The last pass keeps a string this short whole when all of them fit: ids, subjects and sha256 digests (64 hex),
# whose prefix could match another's (code review de478c75 L2).
_KEEP_WHOLE = 64
_KEYS_MAX = 30
_DEPTH_MAX = 4


def _shrink(value: Any, depth: int = 0, string_max: int = _STRING_MAX) -> Any:
    """``value`` with its strings clipped and its lists and maps truncated, so what is serialised is
    already small enough. Cutting the serialised text instead produced invalid JSON, and ``page``
    reads every row with ``json.loads``: one long row made a whole day's audit log a 500."""
    if isinstance(value, str):
        return _keep_hash(value, string_max)
    if isinstance(value, list):
        kept = [_shrink(v, depth + 1, string_max) for v in value[:_LIST_MAX]]
        return [*kept, f"... {len(value) - _LIST_MAX} more"] if len(value) > _LIST_MAX else kept
    if isinstance(value, dict):
        if depth >= _DEPTH_MAX:
            return f"... {len(value)} keys"
        return {str(k)[:60]: _shrink(v, depth + 1, string_max) for k, v in list(value.items())[:_KEYS_MAX]}
    return value


_HASH_TAIL = re.compile(r" \(sha256:[0-9a-f]{12}\)\Z")  # \Z: "$" also matches before a final newline


def _keep_hash(text: str, room: int) -> str:
    """``text`` cut to ``room`` characters, keeping an address's ``(sha256:...)`` tail whole: it is what ties a
    clipped row to the stored address (code review 43e7fee6 L1)."""
    tail = _HASH_TAIL.search(text)
    if tail is None or len(text) <= room:
        return text[:room]
    return text[: tail.start()][: max(room - len(tail.group()), 0)] + tail.group()


def _escaped_prefix(text: str, budget: int) -> str:
    """The longest prefix of ``text`` that JSON writes in at most ``budget`` characters, cut on whole characters."""
    widths = itertools.accumulate(len(json.dumps(char)) - 2 for char in text)
    return text[: sum(1 for _ in itertools.takewhile(lambda width: width <= budget, widths))]


def _width(text: str) -> int:
    tail = _HASH_TAIL.search(text)
    return len(json.dumps(text)) - 2 - (len(tail.group()) if tail else 0)


def _string_widths(value: Any) -> list[int]:
    """What each string in ``value`` adds to the skeleton when kept whole: its width as JSON writes it, quotes left
    out, less a hash tail the skeleton already holds (code review a48e2c10 N1)."""
    if isinstance(value, str):
        return [_width(value)]
    if isinstance(value, list):
        return [w for v in value for w in _string_widths(v)]
    if isinstance(value, dict):
        return [w for v in value.values() for w in _string_widths(v)]
    return []


def _level(widths: list[int], room: int) -> int:
    """The largest budget with every string clipped to it fitting in ``room``: what a short string does not use goes
    to the longer ones, so ids and digests stay whole beside many long names (code review de478c75 L2)."""
    total, left = room, len(widths)
    for width in sorted(widths):
        if width > room // left:
            return room // left
        room -= width
        left -= 1
    return total  # every string fits whole


def _clip_strings(value: Any, budget: int, keep: int = 0) -> Any:
    """``value`` with each string wider than ``keep`` (``_width``: as JSON writes it, less a hash tail) clipped to
    ``budget``."""
    if isinstance(value, str):
        if _width(value) <= max(keep, budget):
            return value
        # ``budget`` is for the text before a hash tail, which the skeleton already holds: reserving the tail again
        # cut a long host down to the bare tail (code review portleo L1).
        tail = _HASH_TAIL.search(value)
        head = value[: tail.start()] if tail else value
        return _escaped_prefix(head, budget) + (tail.group() if tail else "")
    if isinstance(value, list):
        return [_clip_strings(v, budget, keep) for v in value]
    if isinstance(value, dict):
        return {k: _clip_strings(v, budget, keep) for k, v in value.items()}
    return value


def _details_json(details: dict[str, Any] | None) -> str:
    body = json.dumps(details or {}, default=str, sort_keys=True)
    if len(body) <= DETAILS_MAX:
        return body
    for string_max in (_STRING_MAX, _STRING_MAX_TIGHT):
        shrunk = _shrink(details or {}, string_max=string_max)
        body = json.dumps(shrunk, default=str, sort_keys=True)
        if len(body) <= DETAILS_MAX:
            return body
    # Fitted by construction: what the row's structure leaves is shared out among the strings, measured as JSON
    # writes them (an emoji is 12 characters, a non-ASCII letter 6), so a row of many long strings, a
    # source.update's before and after say, keeps its keys and a prefix of each (code review 43e7fee6 L2).
    # From the first clip, not the tight one: a name cut to 60 would pass for a short string kept whole.
    shrunk = _shrink(details or {})
    widths = _string_widths(shrunk)
    skeleton = len(json.dumps(_clip_strings(shrunk, 0), default=str, sort_keys=True))
    if widths and skeleton <= DETAILS_MAX:
        # Fits: each string grows by at most the smaller of its width and the level, and a hash tail is already in
        # the skeleton.
        room = DETAILS_MAX - skeleton
        short = sum(w for w in widths if w <= _KEEP_WHOLE)
        keep = _KEEP_WHOLE if short <= room else 0
        long = [w for w in widths if w > keep]
        # Never empty: had every string fitted whole, the first clip's row would have fitted too.
        level = _level(long, room - short if keep else room)
        out = json.dumps(_clip_strings(shrunk, level, keep), default=str, sort_keys=True)
        # Checked, not trusted: a later change to the widths must fall to the marker, never past the cap
        # (security review portleo2 NIT-1).
        if len(out) <= DETAILS_MAX:
            return out
    # Still too large (very many keys): keep a valid, readable marker rather than a cut string. Each of the 20 key
    # names is at most 40 characters of JSON, so the marker stays under 1,000 whatever the keys (code review
    # portleo M1); a cut name ends with a short hash of the whole key, so cut names stay apart (portleo2 L1).
    return json.dumps({"truncated": True, "keys": [_key_name(k) for k in sorted(str(k) for k in (details or {}))[:20]]})


def _key_name(key: str) -> str:
    if len(json.dumps(key)) - 2 <= 40:
        return key
    return _escaped_prefix(key, 31) + "~" + hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]


# A list longer than ``_LIST_MAX`` is carried on continuation rows rather than cut to "... N more":
# offboarding a user removed from 40 radars recorded ten slugs (B3-044). Bounded, so one call cannot
# write an unbounded number of rows.
CONTINUATION_ROWS_MAX = 50


def _split(details: dict[str, Any] | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``details`` with each long top-level list cut to its first ``_LIST_MAX`` items, and the rest as
    continuation rows (``{key: chunk, "part": n, "of": total}``)."""
    body = dict(details or {})
    long_lists = {k: v for k, v in body.items() if isinstance(v, list) and len(v) > _LIST_MAX}
    rows: list[dict[str, Any]] = []
    for key, values in long_lists.items():
        body[key] = values[:_LIST_MAX]
        for start in range(_LIST_MAX, len(values), _LIST_MAX):
            rows.append({key: values[start : start + _LIST_MAX]})
    rows = rows[:CONTINUATION_ROWS_MAX]
    if rows:
        body["continued_rows"] = len(rows)
    return body, [{**row, "part": n, "of": len(rows)} for n, row in enumerate(rows, 1)]


class AuditLog:
    def __init__(self, table: Any, clock: Clock | None = None, ids: IdGenerator | None = None) -> None:
        self._t = table
        self._clock = clock or SystemClock()
        self._ids = ids or IdGenerator(self._clock)

    def record(self, principal: Principal, action: str, target: str, details: dict[str, Any] | None = None) -> None:
        self.record_actor(principal.actor, principal.email or "", action, target, details)

    def record_actor(
        self, actor: str, email: str, action: str, target: str, details: dict[str, Any] | None = None
    ) -> None:
        """A row for a change no signed-in user made (autopilot, a module run). A long list in the
        details continues on ``<action>.continued`` rows with the same target."""
        now = self._clock.now()
        main, continued = _split(details)
        for row_action, row in [(action, main), *((f"{action}.continued", c) for c in continued)]:
            item = {
                "pk": f"AUDIT#{now.strftime('%Y-%m-%d')}",
                "sk": f"{iso(now)}#{self._ids.uuid7()}",
                "kind": "audit",
                "actor": actor,
                "email": email,
                "action": row_action,
                "target": target[:300],
                "details": _details_json(row),
                "at": iso(now),
                "ttl": int(now.timestamp()) + AUDIT_TTL_DAYS * 86400,  # the tables' TTL attribute
            }
            try:
                self._t.put_item(
                    Item=item,
                    # Never over an existing row: with the tool gate's PutItem-only grant, the audit log is
                    # append-only (code review leo-relevance r14 #4).
                    ConditionExpression="attribute_not_exists(pk)",
                    # The row that stopped it comes back with the error, so no read (which the grant does not
                    # allow) is needed to tell this call's own row from another's (code review r54 #4).
                    ReturnValuesOnConditionCheckFailure="ALL_OLD",
                )
            except ClientError as err:
                if err.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                # An SDK retry of a put whose reply was lost finds this call's own row: it is written (r53 #1).
                # Any other row at the key is a different event's, and losing this one is not silent.
                held = _held_row(err.response.get("Item"))
                if held is None or any(held.get(k) != item[k] for k in ("actor", "action", "target", "details")):
                    raise

    def page(self, date: str, limit: int = 200, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """One page of a day's rows, newest first, and the cursor for the next (a busy day has more than
        any single page holds)."""
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
            raise ValidationError("date must be YYYY-MM-DD")
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": Key("pk").eq(f"AUDIT#{date}"),
            "ScanIndexForward": False,
            "Limit": max(1, min(limit, 1000)),
        }
        start = decode_cursor(cursor, TABLE_KEYS, ("pk", f"AUDIT#{date}"))
        if start:
            kwargs["ExclusiveStartKey"] = start
        res = self._t.query(**kwargs)
        return [
            {
                # Every field is read defensively: one malformed row must not make the whole day's
                # page a 500 (which is how a long details blob used to hide a day's audit log).
                "at": str(i.get("at", "")),
                "actor": str(i.get("actor", "")),
                "email": str(i.get("email", "")),
                "action": str(i.get("action", "")),
                "target": str(i.get("target", "")),
                "details": _parse_details(i.get("details")),
            }
            for i in res.get("Items", [])
        ], encode_cursor(res.get("LastEvaluatedKey"))


def _parse_details(raw: Any) -> Any:
    """A row's details, tolerating one written before they were capped structurally: a bad row shows
    as text instead of failing the whole day's page."""
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {"unparsed": str(raw)[:DETAILS_MAX]}
    return parsed if isinstance(parsed, dict) else {"unparsed": str(raw)[:DETAILS_MAX]}


def _held_row(raw: Any) -> dict[str, Any] | None:
    """The row a failed put condition returned (``ReturnValuesOnConditionCheckFailure``), in plain values."""
    if not isinstance(raw, dict) or not raw:
        return None
    d = TypeDeserializer()
    try:
        return {k: d.deserialize(v) for k, v in raw.items()}
    except (TypeError, ValueError):
        return None
