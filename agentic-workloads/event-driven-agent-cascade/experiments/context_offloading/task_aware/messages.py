# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Helpers for reading Strands (Bedrock Converse) message lists.

Tool results arrive with role ``user``, so every check here looks at content block
types, never at the role alone.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

RETRIEVAL_TOOL_NAME = "retrieve_context"

# Strands treats a text block ending in " [ref: <key>]" or " [refs: <k1>, <k2>]" as an
# offload placeholder: it is never re-stashed, and retrieve_context accepts the key.
_REFS_SUFFIX = re.compile(r" \[refs?: [^\]]+\]$")


def format_refs(refs: list[str]) -> str:
    """Format stash keys the way Strands recognises offload placeholders."""
    if len(refs) == 1:
        return f" [ref: {refs[0]}]"
    return f" [refs: {', '.join(refs)}]"


def is_placeholder_text(text: str) -> bool:
    return bool(_REFS_SUFFIX.search(text))


def estimate_tokens(value: Any) -> int:
    """Cheap token estimate (about 4 characters per token). Used only for size cut-offs."""
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return max(1, len(text) // 4)


def is_user_text(message: dict) -> bool:
    """True for a message the user typed: role user, has text, carries no tool result."""
    if message.get("role") != "user":
        return False
    content = message.get("content", [])
    has_text = any("text" in block for block in content)
    has_tool_result = any("toolResult" in block for block in content)
    return has_text and not has_tool_result


def text_of(message: dict) -> str:
    """Concatenated text blocks of a message (tool requests and results excluded)."""
    return " ".join(block["text"] for block in message.get("content", []) if "text" in block).strip()


def has_tool_use(message: dict) -> bool:
    return any("toolUse" in block for block in message.get("content", []))


def tool_use_map(messages: list[dict]) -> dict[str, dict]:
    """Map toolUseId -> {"name", "input"} for every tool request in the conversation."""
    out: dict[str, dict] = {}
    for message in messages:
        for block in message.get("content", []):
            if "toolUse" in block:
                tool_use = block["toolUse"]
                out[tool_use["toolUseId"]] = {"name": tool_use.get("name", "?"), "input": tool_use.get("input", {})}
    return out


@dataclass
class Turn:
    """One user turn: the user's text message and everything up to the next one."""

    number: int
    start: int  # index of the user text message in the message list
    end: int  # exclusive
    indices: list[int] = field(default_factory=list)


def split_turns(messages: list[dict]) -> list[Turn]:
    """Split a message list into user turns. Messages before the first user text are turn 0."""
    starts = [i for i, m in enumerate(messages) if is_user_text(m)]
    turns: list[Turn] = []
    if starts and starts[0] > 0:
        turns.append(Turn(0, 0, starts[0], list(range(0, starts[0]))))
    for n, start in enumerate(starts, start=1):
        end = starts[n] if n < len(starts) else len(messages)
        turns.append(Turn(n, start, end, list(range(start, end))))
    return turns


def preview(text: str, words: int = 15) -> str:
    parts = text.split()
    snippet = " ".join(parts[:words])
    return snippet + ("…" if len(parts) > words else "")


def truncate(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"
