# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A module run's configured sources: their administrator instructions and the cursors the model writes.

* **Instructions** (A3-006). An administrator's per-source instruction ("only the /press section; use
  page=N") is configuration, but ``source_list`` returns it inside the untrusted-output fence, beside the
  cursor the model wrote, where the shared rules say nothing is to be followed. The runtime therefore
  reads the instructions itself at the start of the run and puts them in the run message (defanged, as
  module instructions are), and removes them from what ``source_list`` shows the model.
* **Cursors** (A3-005). The model writes each source's resume point from what it read, and the next
  run is told to resume there, so a hostile feed item could make it save a cursor that skips the source
  for good ("after the post titled <one that never comes>", a year-2099 timestamp) or carries text for
  the next run. A cursor must be an RFC 3339 time (a future one is clamped to now), the address of an
  item on a host the run read, or a page token (no spaces, at most ``MAX_TOKEN`` characters). Every
  cursor a run saves is reported in its summary.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

from insights_radar.core.clock import iso, parse_iso
from insights_radar.core.defang import Defang
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent, BeforeToolsEvent, HookProvider, HookRegistry

MAX_TOKEN = 200
MAX_INSTRUCTION = 4000
# Sources one run lists: with the source watcher, a run reads only the sources with new items, so a deployment can
# watch hundreds (one deployment: over a hundred official sources across Asia-Pacific).
MAX_SOURCES = 500
_TOKEN = re.compile(rf"[A-Za-z0-9._~:+/=,-]{{1,{MAX_TOKEN}}}")


SCOUT_PASS_SIZE = 6


def scout_passes(listing: Any) -> list[list[dict[str, Any]] | None]:
    """The sources a Scout run works through, a few at a time.

    One conversation over every source re-sends the whole growing context (fetched pages included) on each
    model call, so a 50-source run cost tens of millions of cached tokens (CTR HC-111). A run with more than
    SCOUT_PASS_SIZE sources works in passes of that many, each a fresh conversation; ``[None]`` means one
    pass over everything, as before.

    The passes go least recently read first. A run that stops early (the module's daily budget, a block)
    starts over at pass 1 next time, so with the listing's own order (by id) the last passes were never
    reached once a deployment had more sources than one day's budget covers: on one deployment, 24 sources and a
    2,000,000-token day left Australia, the Philippines, Taiwan and CBP unread. The order is the source's
    ``tried_at``, which the runtime stamps on every fetch of it, read or failed (not a cursor save the model
    makes, nor an admin's edit, which moved ``updated_at``); a source never tried, new ones included, sorts
    first."""
    sources = listing.get("sources") if isinstance(listing, dict) else None
    found = [s for s in (sources or [])[:MAX_SOURCES] if isinstance(s, dict)]
    # The source watcher (backend modules/watch.py) checks sources without a model: a watched source with an empty
    # inbox has nothing new, so it is left out; a source not watched yet is read as before.
    work = [s for s in found if not s.get("watched") or inbox_items(s)]
    if not work:
        return [] if found else [None]
    if len(work) <= SCOUT_PASS_SIZE:
        # One unnamed pass only when nothing is watched and no inbox holds items (as before the watcher): any other
        # pass is named, so the Scout is told which sources hold inbox items to triage and acknowledge (r79 #1).
        # Watched over every listed source: a watched one with an empty inbox still makes the pass named (r81 #1).
        named = any(s.get("watched") for s in found) or any(inbox_items(s) for s in work)
        return [work] if named else [None]
    found = work
    # Last attempt, read or not (falling back to the last read): a source that keeps failing goes to the back
    # like one that was read, instead of taking the first pass every run (code review r15).
    found.sort(key=lambda s: str(s.get("tried_at") or s.get("read_at") or ""))  # stable: ties keep the listing order
    return [found[i : i + SCOUT_PASS_SIZE] for i in range(0, len(found), SCOUT_PASS_SIZE)]


def inbox_items(source: dict[str, Any]) -> list[dict[str, Any]]:
    """A source's new items from the watcher, as source_list gave them (each with its fingerprint ``fp``)."""
    inbox = source.get("inbox")
    return [i for i in inbox if isinstance(i, dict) and isinstance(i.get("fp"), str)] if isinstance(inbox, list) else []


def pass_note(batch: list[dict[str, Any]], number: int, total: int) -> str:
    """The run-message line that limits one pass to its own sources. Worded as a statement: with the
    instructions header, imperative lines here tripped the guardrail's prompt-attack filter (E2E F16c). Only ids
    and counts: the items' titles come from the pages, so they stay in source_list's fenced result."""
    parts = []
    for s in batch:
        sid = Defang.neutralize(str(s.get("id", "")), 40)
        n = len(inbox_items(s))
        # Any source with items, a failed one's too: the Scout triages and acknowledges them (code review r81 #5).
        parts.append(f"{sid} ({n} new item{'s' if n != 1 else ''} in its inbox)" if s.get("watched") or n else sid)
    return (
        f"THIS PASS ({number} of {total}) covers these sources: {', '.join(parts)}. The other sources belong to "
        "other passes."
    )


def instructions_block(listing: Any) -> str:
    """The run-message block that carries each source's administrator instruction, or ``""``."""
    sources = listing.get("sources") if isinstance(listing, dict) else None
    lines = []
    for source in (sources or [])[:MAX_SOURCES]:
        if not isinstance(source, dict) or not str(source.get("instruction") or "").strip():
            continue
        text = Defang.neutralize(source["instruction"], MAX_INSTRUCTION)
        lines.append(f"- source {Defang.neutralize(source.get('id', ''), 40)}: {text}")
    if not lines:
        return ""
    return "SOURCE NOTES (from the administrator, one per source):\n" + "\n".join(lines)


class InboxAckHook(HookProvider):
    """Guards the Scout's own inbox acknowledgement (code review leo-relevance r87 #2, #3, #5). The model picks the
    fps before any call of its response has run, so an ack that shares its response with any other work call, or
    one where another call failed or was refused, is refused: it acknowledges after it has seen the results. A
    source outside the current pass is refused too: its pass triages it. A successful ack tells ``on_ack``, as
    triage is work even when every item was skipped."""

    def __init__(self, on_ack: Callable[[], None] | None = None) -> None:
        self.batch: set[str] | None = None  # the current pass's source ids; None for an unnamed pass
        self._failed = False
        self._expected = 0  # the response's other calls, and how many of them have come back
        self._done = 0
        self._work = 0
        self._on_ack = on_ack

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolsEvent, self.new_response)
        registry.add_callback(BeforeToolCallEvent, self.before_tool)
        registry.add_callback(AfterToolCallEvent, self.after_tool)

    def new_response(self, event: BeforeToolsEvent) -> None:
        self._failed = False
        self._done = 0
        content = (getattr(event, "message", None) or {}).get("content") or []
        uses = [b.get("toolUse") or {} for b in content if isinstance(b, dict) and "toolUse" in b]
        self._expected = sum(1 for u in uses if str(u.get("name", "")) != "source_inbox_ack")
        # Work calls (a fetch, a save) sharing the response: the model chose the fps before their results came
        # back, so the ack waits for its own response, as the prompt says (code review 7d6a3cc1 L3).
        self._work = sum(1 for u in uses if str(u.get("name", "")) not in BOOKKEEPING)

    def before_tool(self, event: BeforeToolCallEvent) -> None:
        if str(event.tool_use.get("name", "")) != "source_inbox_ack" or event.cancel_tool:
            return  # another hook's refusal stands, with its own reason (code review r88 #3)
        args = event.tool_use.get("input")
        source_id = str((args if isinstance(args, dict) else {}).get("source_id", ""))[:40]
        # A call that never came back (one Strands rejected before running it) counts as failed (r88 #7).
        if self._work:
            event.cancel_tool = (
                "source_inbox_ack refused: send it in its own response, after you have seen the results of the "
                "fetches and saves it depends on"
            )
        elif self._failed or self._done < self._expected:
            event.cancel_tool = (
                "source_inbox_ack refused: a call in this response failed or was refused; acknowledge in a later "
                "turn, after you have seen the results, and leave out what was not saved"
            )
        elif self.batch is not None and source_id not in self.batch:
            event.cancel_tool = "source_inbox_ack refused: that source belongs to another pass, which triages it"

    def after_tool(self, event: AfterToolCallEvent) -> None:
        name = str((getattr(event, "tool_use", None) or {}).get("name", ""))
        result = event.result if isinstance(event.result, dict) else {}
        ok = not getattr(event, "cancel_message", None) and result.get("status") == "success"
        if name == "source_inbox_ack":
            # Triage only when the ack cleared something: an empty or stale one is no work (r88 #1).
            if ok and self._on_ack is not None and _acked(result) > 0:
                self._on_ack()
            return
        self._done += 1
        if not ok and name not in BOOKKEEPING:  # a refused budget_status says nothing about a save (r88 #5)
            self._failed = True


# Calls a run makes to keep its own books, whatever its work: they say nothing about whether it did any. The
# runner's checks use this set; it lives here so the ack hook's set cannot drift from it (code review r90 #6).
BOOKKEEPING_TOOLS = frozenset(
    {
        "run_context",
        "run_definition",
        "budget_status",
        "progress_update",
        "source_update_cursor",
        "source_inbox_ack",
        "kg_schema",
    }
)
# Calls whose refusal says nothing about a save: the bookkeeping above and skill_load. A refused cursor save does
# not block the ack (code review r89 #3).
BOOKKEEPING = BOOKKEEPING_TOOLS | {"skill_load"}
_ACKED = re.compile(r'"acked"\s*:\s*(\d+)')


def _stored_cursor(result: dict[str, Any]) -> str:
    """The cursor a source_update_cursor result says the backend stored (code review r91 #7), or ''."""
    for block in result.get("content") or []:
        try:
            body = json.loads(str(block.get("text", ""))) if isinstance(block, dict) else None
        except ValueError:
            continue
        body = body.get("result", body) if isinstance(body, dict) else None
        if isinstance(body, dict) and isinstance(body.get("cursor"), str):
            return str(body["cursor"])[:200]
    return ""


def _acked(result: Any) -> int:
    """The count a source_inbox_ack result reports: its JSON text, or 0."""
    for block in (result.get("content") if isinstance(result, dict) else None) or []:
        found = _ACKED.search(str(block.get("text", "")) if isinstance(block, dict) else "")
        if found:
            return int(found.group(1))
    return 0


class SourceHook(HookProvider):
    def __init__(self, read_hosts: Callable[[], set[str]], now: Callable[[], datetime] | None = None) -> None:
        self._read_hosts = read_hosts
        self._now = now or (lambda: datetime.now(UTC))
        self.cursors: dict[str, str] = {}
        self._asked: dict[str, tuple[str, str]] = {}

    def register_hooks(self, registry: HookRegistry, **kwargs: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.before_tool)
        registry.add_callback(AfterToolCallEvent, self.after_tool)

    def before_tool(self, event: BeforeToolCallEvent) -> None:
        if str(event.tool_use.get("name", "")) != "source_update_cursor":
            return
        args = event.tool_use.get("input")
        args = args if isinstance(args, dict) else {}
        cursor, reason = self.checked(str(args.get("cursor") or ""))
        if reason:
            event.cancel_tool = f"source_update_cursor refused: {reason}"
            return
        if cursor != args.get("cursor"):
            event.tool_use = {**event.tool_use, "input": {**args, "cursor": cursor}}
        # Counted as set only once the backend has saved it (code review r90 #4).
        # Strands' ToolUse requires a toolUseId; one without could not be matched to its result (r91 #7, r92 #5).
        if event.tool_use.get("toolUseId"):
            self._asked[str(event.tool_use["toolUseId"])] = (str(args.get("source_id", ""))[:40], cursor)

    def checked(self, cursor: str) -> tuple[str, str | None]:
        """The cursor to save, or why it is refused."""
        text = cursor.strip()
        try:
            at = parse_iso(text)
        except ValueError:  # parse_iso answers a time with no UTC value so too (code review r93 #1, r94 #1)
            pass
        else:
            return iso(min(at, self._now())), None  # a cursor in the future would skip every later item
        try:
            parts = urlsplit(text)
        except ValueError:
            parts = None
        if parts is not None and parts.scheme in ("http", "https") and parts.hostname:
            if parts.hostname.lower() in self._read_hosts():
                return text, None
            return "", "a cursor address must be an item this run read on that source"
        if _TOKEN.fullmatch(text):
            return text, None
        return "", (
            "a cursor is the RFC 3339 time of the newest item you processed, that item's address, or the "
            f"source's own page token (no spaces, at most {MAX_TOKEN} characters)"
        )

    def after_tool(self, event: AfterToolCallEvent) -> None:
        """``source_list`` without the administrator instructions, which the run message already carries.
        Registered after the fence, so it runs before it (``AfterToolCallEvent`` runs in reverse). A cursor
        save the backend accepted is recorded for the run summary (code review r90 #4)."""
        name = str(event.tool_use.get("name", ""))
        if name == "source_update_cursor":
            asked = self._asked.pop(str(event.tool_use.get("toolUseId") or ""), None)
            result: dict[str, Any] = cast(dict[str, Any], event.result) if isinstance(event.result, dict) else {}
            if asked and result.get("status") == "success" and not getattr(event, "cancel_message", None):
                self.cursors[asked[0]] = _stored_cursor(result) or asked[1]
            return
        if name != "source_list" or not isinstance(event.result, dict):
            return
        content = []
        for block in event.result.get("content") or []:
            content.append(self._without_instructions(block))
        event.result = {**event.result, "content": content}

    @staticmethod
    def _without_instructions(block: Any) -> Any:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            return block
        try:
            listing = json.loads(block["text"])
        except ValueError:
            return block
        for source in (listing.get("sources") or []) if isinstance(listing, dict) else []:
            if isinstance(source, dict) and source.pop("instruction", None):
                source["instruction"] = "(in the run message)"
        return {**block, "text": json.dumps(listing, ensure_ascii=False)}

    def summary_lines(self) -> list[str]:
        """One line for every cursor the run moved: bookkeeping, so it reads after the run's own account
        (E2E F17: ten cursor lines led the summary and its one-line preview showed only the first)."""
        if not self.cursors:
            return []
        moved = "; ".join(f"{sid} to {Defang.neutralize(c, 120)}" for sid, c in self.cursors.items())
        return [f"cursors set for {len(self.cursors)} source(s): {moved}"]
