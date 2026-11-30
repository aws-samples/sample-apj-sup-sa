# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""TaskAwareOffload: a Strands ContextManager strategy.

A *turn* starts at each new user text message. In an event-driven agent that is each
incoming event (a new exception, a vendor email, a manager decision) delivered as a message.
The strategy runs only at the first model call of a turn, never inside the tool loop, and
makes one Strands Decider call that answers, for the new message:

  * does it start a new task?              (yes/no)
  * is it about task Tn?                   (yes/no, one question per open or recently closed task)
  * was task Tn completed in the last turn? (yes/no, one per open task)
  * is long text from the last turn still needed? (yes/no, one per message)

Content belongs to the tasks of the turn it arrived in. Then, in one batch:

  * content of a turn with at least one OPEN task is kept, however old it is;
  * large content (tool results, documents, retrieved content) of a turn whose tasks are all
    CLOSED is offloaded;
  * content of turns linked to no task is offloaded once outside the protected recent turns;
  * long text no open task needs (relevance below the threshold) is offloaded outside the
    protected recent turns.

Nothing is deleted: each block is replaced by a placeholder ending in Strands' ``[ref: ...]``
token, and the agent can bring it back with the ``retrieve_context`` tool.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from cascade.decider_client import DeciderClient, DeciderError
from .messages import (
    RETRIEVAL_TOOL_NAME,
    Turn,
    estimate_tokens,
    format_refs,
    has_tool_use,
    is_placeholder_text,
    is_user_text,
    preview,
    split_turns,
    text_of,
    tool_use_map,
    truncate,
)
from .tasks import TaskSpace

logger = logging.getLogger(__name__)

MAX_RELEVANCE_QUESTIONS = 30  # System One allows 64 questions per call
MESSAGE_CHARS_IN_STATE = 600
TOOL_PREVIEW_CHARS = 200
TASK_CHARS_IN_STATE = 300
MAX_CLOSED_OPTIONS = 5


class TaskAwareOffload:
    """Task-aware offloading strategy for ``strands.experimental.context_manager.ContextManager``."""

    def __init__(
        self,
        decider: DeciderClient | None = None,
        *,
        about_threshold: float = 0.5,
        new_task_threshold: float = 0.5,
        done_threshold: float = 0.6,
        relevance_threshold: float = 0.3,
        protect_turns: int = 1,
        min_offload_tokens: int = 500,
        min_text_tokens: int = 200,
    ) -> None:
        self.decider = decider or DeciderClient()
        self.about_threshold = about_threshold
        self.new_task_threshold = new_task_threshold
        self.done_threshold = done_threshold
        self.relevance_threshold = relevance_threshold
        self.protect_turns = protect_turns
        self.min_offload_tokens = min_offload_tokens
        self.min_text_tokens = min_text_tokens

        self.tasks = TaskSpace()
        self.scores: dict[str, float] = {}  # message tracking_id -> P(still needed)
        self.turn_tasks: dict[int, list[str]] = {}  # turn number -> task ids that turn worked on
        self._task_message: dict[str, str] = {}  # task id -> tracking_id of the message that started it
        self._last_handled: str | None = None

        self.decisions: list[dict[str, Any]] = []  # one record per turn, for UI and evaluation
        self.events: list[dict[str, Any]] = []  # one record per offloaded block
        self.errors: list[str] = []

    @property
    def name(self) -> str:
        return "task_aware_offload"

    # ------------------------------------------------------------------ entry point

    async def apply(self, context: Any) -> bool:
        if context.overflow:
            return False  # leave overflow to ContextManager's emergency truncation
        messages = context.messages
        if not messages or not is_user_text(messages[-1]):
            return False  # inside the tool loop: never touch the context
        marker = messages[-1].get("tracking_id") or f"idx-{len(messages)}"
        if marker == self._last_handled:
            return False
        self._last_handled = marker

        turns = split_turns(messages)
        current = turns[-1]
        previous = turns[-2] if len(turns) >= 2 and turns[-2].number >= 1 else None

        try:
            await self._decide(messages, previous, current)
        except DeciderError as exc:
            # Fail safe: without a decision, offload nothing this turn.
            self.errors.append(str(exc))
            logger.warning("task_aware_offload | Decider unavailable, skipping this turn: %s", exc)
            return False

        if context.stash is None:
            self.errors.append("ContextManager stash is disabled; nothing can be offloaded safely")
            return False
        return await self._offload(context, turns, current)

    # ------------------------------------------------------------------ decide

    def _candidate_tasks(self) -> list:
        open_tasks = self.tasks.open_tasks()
        closed = [t for t in self.tasks.tasks.values() if not t.is_open][-MAX_CLOSED_OPTIONS:]
        return open_tasks + closed

    def _build_request(
        self, messages: list[dict], previous: Turn | None, current: Turn
    ) -> tuple[str, dict[str, dict], dict[str, str]]:
        lines = ["TASKS:"]
        candidates = self._candidate_tasks()
        if candidates:
            for task in candidates:
                status = "open" if task.is_open else "finished"
                lines.append(f"[{task.id}] ({status}, from turn {task.opened_turn}): '{truncate(task.text, TASK_CHARS_IN_STATE)}'")
        else:
            lines.append("none")

        rel_targets: dict[str, str] = {}  # question id -> tracking_id
        if previous is not None:
            lines += ["", "PREVIOUS TURN:"]
            tools = tool_use_map(messages)
            n = 0
            for idx in previous.indices:
                message = messages[idx]
                for block in message.get("content", []):
                    if "toolResult" in block:
                        tool_result = block["toolResult"]
                        name = tools.get(tool_result["toolUseId"], {}).get("name", "tool")
                        body = json.dumps(tool_result.get("content", []), default=str)
                        lines.append(f"(tool result from {name}: {truncate(body, TOOL_PREVIEW_CHARS)})")
                text = text_of(message)
                if not text or is_placeholder_text(text) or (has_tool_use(message) and len(text) < 40):
                    continue
                n += 1
                label = f"m{n}"
                lines.append(f"[{label}] {message['role']}: '{truncate(text, MESSAGE_CHARS_IN_STATE)}'")
                tracking_id = message.get("tracking_id")
                if (
                    tracking_id
                    and len(rel_targets) < MAX_RELEVANCE_QUESTIONS
                    and not self._defines_task(tracking_id)
                    and estimate_tokens(text) >= self.min_text_tokens
                ):
                    rel_targets[f"rel_{label}"] = tracking_id

        lines += ["", f"NEW MESSAGE: '{truncate(text_of(messages[current.start]), MESSAGE_CHARS_IN_STATE)}'"]
        state = "\n".join(lines)

        questions: dict[str, dict] = {
            "new_task": {
                "type": "noul",
                "instructions": "Does the NEW MESSAGE start a piece of work that none of the TASKS covers?",
            }
        }
        for task in candidates:
            questions[f"about_{task.id}"] = {
                "type": "noul",
                "instructions": f"Is the NEW MESSAGE about the same item as task {task.id}: '{truncate(task.text, 160)}'?",
            }
        if previous is not None:
            for task in self.tasks.open_tasks():
                questions[f"done_{task.id}"] = {
                    "type": "noul",
                    "instructions": (
                        f"Does the PREVIOUS TURN show that task {task.id} ('{truncate(task.text, 160)}') "
                        "has been completed, with a final action taken?"
                    ),
                }
            for qid in rel_targets:
                label = qid.removeprefix("rel_")
                questions[qid] = {
                    "type": "noul",
                    "instructions": (
                        f"Is message [{label}] needed to finish any open task or the NEW MESSAGE "
                        "(it contains facts, IDs, amounts or decisions those tasks depend on)?"
                    ),
                }
        return state, questions, rel_targets

    async def _decide(self, messages: list[dict], previous: Turn | None, current: Turn) -> None:
        state, questions, rel_targets = self._build_request(messages, previous, current)
        answer = await asyncio.to_thread(self.decider.ask, state, questions)

        # 1. tasks completed in the previous turn
        closed = []
        for task in self.tasks.open_tasks():
            p_done = answer.noul.get(f"done_{task.id}")
            if p_done is not None and p_done >= self.done_threshold:
                self.tasks.close(task.id, current.number)
                closed.append(task.id)

        # 2. which tasks the new message is about (possibly several), and whether it starts one
        about = [
            qid.removeprefix("about_")
            for qid, p in answer.noul.items()
            if qid.startswith("about_") and p >= self.about_threshold
        ]
        for task_id in about:
            if not self.tasks.tasks[task_id].is_open:  # going back to a finished task re-opens it
                self.tasks.tasks[task_id].closed_turn = None
            self.tasks.attach(task_id, current.number)
        task_ids = list(about)
        user_message = messages[current.start]
        if answer.noul["new_task"] >= self.new_task_threshold and not about:
            task = self.tasks.new(text_of(user_message), current.number)
            if user_message.get("tracking_id"):
                self._task_message[task.id] = user_message["tracking_id"]
            task_ids.append(task.id)
        self.turn_tasks[current.number] = task_ids

        # 3. relevance of the previous turn's long text (cached; never re-scored)
        for qid, tracking_id in rel_targets.items():
            self.scores[tracking_id] = answer.noul[qid]

        category = "new_task" if any(t not in about for t in task_ids) else ("continues" if about else "none")
        self.decisions.append(
            {
                "turn": current.number,
                "intent": category,
                "tasks": task_ids,
                "p_new_task": round(answer.noul["new_task"], 3),
                "closed": closed,
                "relevance": {t: round(self.scores[t], 3) for t in rel_targets.values()},
                "latency_ms": round(answer.latency_ms, 1),
                "questions": len(questions),
            }
        )

    def _defines_task(self, tracking_id: str) -> bool:
        return tracking_id in self._task_message.values()

    # ------------------------------------------------------------------ offload

    async def _offload(self, context: Any, turns: list[Turn], current: Turn) -> bool:
        messages = context.messages
        tools = tool_use_map(messages)
        open_defining = {self._task_message[t.id] for t in self.tasks.open_tasks() if t.id in self._task_message}
        oldest_protected = current.number - self.protect_turns
        changed = False

        for turn in turns:
            if turn.number >= current.number or turn.number == 0:
                continue
            task_ids = self.turn_tasks.get(turn.number, [])
            any_open = any(self.tasks.tasks[t].is_open for t in task_ids)
            all_closed = bool(task_ids) and not any_open
            if any_open:
                continue  # an open task may still need anything from this turn
            protected = turn.number >= oldest_protected
            # Large content goes as soon as every task it served is closed; content linked to no
            # task goes once it is outside the protected recent turns.
            large_ok = all_closed or (not task_ids and not protected)
            reason = "closed_task" if all_closed else "no_task"

            for idx in turn.indices:
                message = messages[idx]
                content = message.get("content", [])
                for block_index, block in enumerate(content):
                    if "toolResult" in block:
                        if large_ok and self._offload_tool_result(block, tools, turn.number, current.number, reason):
                            changed = True
                        continue
                    if "document" in block:
                        if large_ok and await self._offload_document(context, message, block_index, turn.number, current.number, reason):
                            changed = True
                        continue
                    if "text" not in block or is_placeholder_text(block["text"]) or has_tool_use(message):
                        continue
                    tracking_id = message.get("tracking_id")
                    if not tracking_id or tracking_id in open_defining or protected:
                        continue
                    if estimate_tokens(block["text"]) < self.min_text_tokens:
                        continue  # short text costs little to keep and is often needed later
                    text_reason = reason if large_ok else None
                    score = self.scores.get(tracking_id)
                    if text_reason is None and score is not None and score < self.relevance_threshold:
                        text_reason = "low_relevance"
                    if text_reason:
                        await context.stash.store_message(message, keep_existing=True)
                        tokens = estimate_tokens(block["text"])
                        label = (
                            f"[Offloaded {message['role']} message from turn {turn.number} ({text_reason.replace('_', ' ')}): "
                            f"\"{preview(block['text'])}\"]"
                        )
                        ref = f"{tracking_id}_{block_index}"
                        content[block_index] = {"text": label + format_refs([ref])}
                        self._record(current.number, turn.number, text_reason, ref, tokens, label)
                        changed = True
        return changed

    def _offload_tool_result(self, block: dict, tools: dict, turn_no: int, now: int, reason: str) -> bool:
        tool_result = block["toolResult"]
        meta = tools.get(tool_result["toolUseId"], {"name": "tool", "input": {}})
        items = tool_result.get("content", [])
        if any("text" in item and is_placeholder_text(item["text"]) for item in items):
            return False
        tokens = estimate_tokens(items)
        if tokens < self.min_offload_tokens:
            return False
        if meta["name"] == RETRIEVAL_TOOL_NAME:
            # Retrieved content is not stashed under its own id, so point back at the original ref.
            original = str(meta["input"].get("reference", "")).strip()
            if not original:
                return False
            label = f"[Previously retrieved content (~{tokens} tokens), offloaded again at turn {now}.]"
            tool_result["content"] = [{"text": label + format_refs([original])}]
            self._record(now, turn_no, "retrieval_" + reason, original, tokens, label)
            return True
        # The ContextManager stashes every tool result when it is added, keyed by toolUseId and index.
        refs = [f"{tool_result['toolUseId']}_{i}" for i in range(len(items))]
        args = truncate(json.dumps(meta["input"], default=str), 120)
        label = (
            f"[Offloaded tool result: {meta['name']}({args}) -> ~{tokens} tokens, captured turn {turn_no}. "
            "Data may have changed since; re-run the tool for current data, or call retrieve_context "
            "with this ref (optionally with a pattern).]"
        )
        tool_result["content"] = [{"text": label + format_refs(refs)}]
        self._record(now, turn_no, reason, ",".join(refs), tokens, label)
        return True

    async def _offload_document(
        self, context: Any, message: dict, block_index: int, turn_no: int, now: int, reason: str
    ) -> bool:
        tracking_id = message.get("tracking_id")
        if not tracking_id:
            return False
        doc = message["content"][block_index]["document"]
        tokens = estimate_tokens(str(doc.get("source", "")))
        if tokens < self.min_offload_tokens:
            return False
        await context.stash.store_message(message, keep_existing=True)
        label = f"[Offloaded document: {doc.get('name', 'document')} ({doc.get('format', '?')}), turn {turn_no}.]"
        ref = f"{tracking_id}_{block_index}"
        message["content"][block_index] = {"text": label + format_refs([ref])}
        self._record(now, turn_no, "document_" + reason, ref, tokens, label)
        return True

    def _record(self, now: int, turn_no: int, rule: str, ref: str, tokens: int, label: str) -> None:
        self.events.append({"at_turn": now, "from_turn": turn_no, "rule": rule, "ref": ref, "tokens": tokens, "label": label})
