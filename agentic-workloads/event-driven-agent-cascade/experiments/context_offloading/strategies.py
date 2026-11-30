# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Context strategies compared in the context-offloading experiment (see README.md here)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from strands.agent.conversation_manager import (
    NullConversationManager,
    SlidingWindowConversationManager,
    SummarizingConversationManager,
)
from strands.experimental.context_manager import ContextManager

from accounts_payable.claude_agent import build_agent
from cascade.decider_client import DeciderClient
from experiments.context_offloading.task_aware import TaskAwareOffload

STRATEGIES = ("none", "caching", "sliding_window", "summarizing", "presets", "task_aware", "task_aware_cached")


@dataclass
class Built:
    agent: Any
    backend: Any
    task_aware: TaskAwareOffload | None = None


def build(strategy: str, backend: Any) -> Built:
    caching = strategy in ("caching", "task_aware_cached")
    if strategy in ("none", "caching"):
        return Built(build_agent(backend, caching=caching, conversation_manager=NullConversationManager()), backend)
    if strategy == "sliding_window":
        return Built(build_agent(backend, caching=False, conversation_manager=SlidingWindowConversationManager(window_size=12)), backend)
    if strategy == "summarizing":
        cm = SummarizingConversationManager(summary_ratio=0.5, preserve_recent_messages=6)
        return Built(build_agent(backend, caching=False, conversation_manager=cm), backend)
    if strategy == "presets":
        cm = ContextManager(strategies=["large_tool_offloading", "stale_tool_cleanup"])
        return Built(build_agent(backend, caching=False, context_manager=cm), backend)
    ta = TaskAwareOffload(DeciderClient())
    return Built(build_agent(backend, caching=caching, context_manager=ContextManager(strategies=[ta])), backend, ta)
