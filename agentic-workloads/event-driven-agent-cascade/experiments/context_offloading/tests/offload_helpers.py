# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent.parent))

from strands._context_manager.stash import Stash  # noqa: E402  (internal; used only to build test fixtures)
from strands.storage.in_memory_storage import InMemoryStorage  # noqa: E402

from cascade.decider_client import DeciderAnswer, DeciderError  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_aws(monkeypatch):
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(key, "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.delenv("DECIDER_SAGEMAKER_ENDPOINT", raising=False)


class FakeDecider:
    """Answers yes/no questions through a policy callback ``noul(qid, state) -> P(yes)``; records calls."""

    def __init__(self, noul=None):
        self.noul = noul or (lambda qid, state: 0.0)
        self.calls: list[tuple[str, dict]] = []
        self.fail = False

    def ask(self, state, questions):
        if self.fail:
            raise DeciderError("simulated outage")
        self.calls.append((state, questions))
        noul = {qid: self.noul(qid, state) for qid, q in questions.items() if q["type"] == "noul"}
        return DeciderAnswer(noul=noul, choice={}, latency_ms=1.0, raw={})


def policy(new=(), about=None, done=(), rel=0.9):
    """Build a policy: P(new_task)=1 when the new message contains a word in ``new``;
    about_Tn=1 when it contains ``about[Tn]``; done_Tn=1 for ids in ``done``; rel_* = ``rel``."""
    about = about or {}

    def fn(qid, state):
        new_msg = state.split("NEW MESSAGE:")[-1].lower()
        if qid == "new_task":
            return 1.0 if any(w in new_msg for w in new) else 0.0
        if qid.startswith("about_"):
            word = about.get(qid.removeprefix("about_"))
            return 1.0 if word and word in new_msg else 0.0
        if qid.startswith("done_"):
            return 1.0 if qid.removeprefix("done_") in done else 0.0
        if qid.startswith("rel_"):
            return rel
        return 0.0

    return fn


@dataclass
class Ctx:
    """Stand-in for strands ContextState with the fields the strategy reads."""

    messages: list
    stash: object | None
    overflow: bool = False
    agent: object = None
    utilization: float = 0.0
    invocation_context: object = None


@pytest.fixture
def stash():
    return Stash(InMemoryStorage(), session_id="s1", agent_id="a1")


_counter = {"n": 0}


def _tid():
    _counter["n"] += 1
    return f"msg{_counter['n']}"


def user(text):
    return {"role": "user", "content": [{"text": text}], "tracking_id": _tid()}


def assistant(text):
    return {"role": "assistant", "content": [{"text": text}], "tracking_id": _tid()}


def tool_call(tool_use_id, name, args, text="Let me check."):
    return {
        "role": "assistant",
        "content": [{"text": text}, {"toolUse": {"toolUseId": tool_use_id, "name": name, "input": args}}],
        "tracking_id": _tid(),
    }


def tool_result(tool_use_id, payload):
    return {
        "role": "user",
        "content": [{"toolResult": {"toolUseId": tool_use_id, "status": "success", "content": [{"json": payload}]}}],
        "tracking_id": _tid(),
    }


async def stash_all(stash, messages):
    """Mimic ContextManager, which stashes every message as it is added."""
    for m in messages:
        await stash.store_message(m)


@pytest.fixture
def builders():
    return {"user": user, "assistant": assistant, "tool_call": tool_call, "tool_result": tool_result}
