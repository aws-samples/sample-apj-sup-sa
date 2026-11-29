# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import asyncio

from offload_helpers import Ctx, FakeDecider, assistant, policy, stash_all, tool_call, tool_result, user

from experiments.context_offloading.task_aware import TaskAwareOffload

BIG = [{"line": i, "text": "x" * 120} for i in range(40)]  # ~1,500+ tokens
LONG = "Contract ACME-MSA-2026 clause 4.2 fixes the unit price at $25.00 until 31 December. " * 12  # >200 tokens


def run(coro):
    return asyncio.run(coro)


def doc_turn(text, tu, tool="get_invoice_document"):
    return [user(text), tool_call(tu, tool, {"id": tu}), tool_result(tu, BIG), assistant(f"Read {tu}.")]


def placeholder(message):
    item = message["content"][0]
    if "toolResult" in item:
        item = item["toolResult"]["content"][0]
    return item.get("text", "")


def test_does_nothing_inside_tool_loop(stash):
    decider = FakeDecider()
    strategy = TaskAwareOffload(decider)
    messages = [user("EVENT new exception EX-01"), tool_call("tu_1", "get_invoice_document", {}), tool_result("tu_1", BIG)]
    assert run(strategy.apply(Ctx(messages, stash))) is False
    assert decider.calls == []


def test_runs_once_per_turn(stash):
    decider = FakeDecider()
    strategy = TaskAwareOffload(decider)
    messages = [user("EVENT new exception EX-01")]
    run(strategy.apply(Ctx(messages, stash)))
    run(strategy.apply(Ctx(messages, stash)))
    assert len(decider.calls) == 1


def test_one_yes_no_question_per_task():
    strategy = TaskAwareOffload(FakeDecider(policy(new=["exception"])))
    m = [user("EVENT new exception EX-01")]
    run(strategy.apply(Ctx(m, None)))
    m += [assistant("Held."), user("EVENT new exception EX-02")]
    run(strategy.apply(Ctx(m, None)))
    _, questions = strategy.decider.calls[-1]
    assert {"new_task", "about_T1", "done_T1"} <= set(questions)
    assert all(q["type"] == "noul" for q in questions.values())


def test_event_about_two_tasks_attaches_to_both(stash):
    p = policy(new=["exception"], about={"T1": "4471", "T2": "4480"})
    strategy = TaskAwareOffload(FakeDecider(p))
    m = [user("EVENT new exception EX-01 INV-4471")]
    run(strategy.apply(Ctx(m, stash)))
    m += [assistant("Held."), user("EVENT new exception EX-02 INV-4480")]
    run(strategy.apply(Ctx(m, stash)))
    m += [assistant("Held."), user("EVENT vendor email about INV-4471 and INV-4480")]
    run(strategy.apply(Ctx(m, stash)))
    assert strategy.turn_tasks[3] == ["T1", "T2"]
    assert strategy.decisions[-1]["intent"] == "continues"


def test_open_task_keeps_its_documents_however_old(stash):
    p = policy(new=["exception"], about={"T1": "4471", "T2": "9901"})
    strategy = TaskAwareOffload(FakeDecider(p), protect_turns=0)
    m = doc_turn("EVENT new exception EX-01 INV-4471", "tu_a")
    run(stash_all(stash, m))
    run(strategy.apply(Ctx(m[:1], stash)))
    for n in range(3):  # three more turns on another task
        turn = doc_turn(f"EVENT new exception EX-02 INV-9901 step {n}", f"tu_b{n}")
        m += turn
        run(stash_all(stash, turn))
        run(strategy.apply(Ctx(m[: len(m) - 3], stash)))
    assert "json" in m[2]["content"][0]["toolResult"]["content"][0]  # T1 still open: kept


def test_closed_task_documents_are_offloaded_and_retrievable(stash):
    done = set()
    base = policy(new=["exception"], about={"T1": "4471"})
    strategy = TaskAwareOffload(FakeDecider(lambda qid, s: 1.0 if qid in done else base(qid, s)))
    m = doc_turn("EVENT new exception EX-01 INV-4471", "tu_a")
    run(stash_all(stash, m))
    run(strategy.apply(Ctx(m[:1], stash)))
    done.add("done_T1")
    m.append(user("EVENT new exception EX-02"))
    run(stash_all(stash, m[-1:]))
    assert run(strategy.apply(Ctx(m, stash))) is True
    result = m[2]["content"][0]["toolResult"]
    assert result["toolUseId"] == "tu_a"
    text = result["content"][0]["text"]
    assert "get_invoice_document" in text and "captured turn 1" in text and text.endswith("[ref: tu_a_0]")
    assert "line" in str(run(stash.retrieve("tu_a_0")))
    assert strategy.events[0]["rule"] == "closed_task"


def test_going_back_to_a_finished_task_reopens_it(stash):
    done = set()
    base = policy(new=["exception"], about={"T1": "4471"})
    strategy = TaskAwareOffload(FakeDecider(lambda qid, s: 1.0 if qid in done else base(qid, s)))
    m = [user("EVENT new exception EX-01 INV-4471")]
    run(strategy.apply(Ctx(m, stash)))
    done.add("done_T1")
    m += [assistant("Approved."), user("EVENT new exception EX-02")]
    run(strategy.apply(Ctx(m, stash)))
    assert not strategy.tasks.tasks["T1"].is_open
    done.clear()
    m += [assistant("Held."), user("EVENT vendor email: INV-4471 was paid twice")]
    run(strategy.apply(Ctx(m, stash)))
    _, questions = strategy.decider.calls[-1]
    assert "about_T1" in questions
    assert strategy.tasks.tasks["T1"].is_open


def test_no_task_content_offloaded_only_outside_protected_turns(stash):
    strategy = TaskAwareOffload(FakeDecider(policy()), protect_turns=1)
    m = doc_turn("EVENT daily digest", "tu_d", tool="get_digest")
    run(stash_all(stash, m))
    run(strategy.apply(Ctx(m[:1], stash)))
    m.append(user("EVENT heartbeat"))
    run(strategy.apply(Ctx(m, stash)))
    assert "json" in m[2]["content"][0]["toolResult"]["content"][0]  # previous turn: protected
    m += [assistant("ok"), user("EVENT heartbeat 2")]
    run(strategy.apply(Ctx(m, stash)))
    assert placeholder(m[2]).endswith("[ref: tu_d_0]")
    assert strategy.events[-1]["rule"] == "no_task"


def test_low_relevance_long_text_offloaded(stash):
    strategy = TaskAwareOffload(FakeDecider(policy(rel=0.1)), protect_turns=0)
    m = [user("EVENT digest"), assistant(LONG)]
    run(stash_all(stash, m))
    run(strategy.apply(Ctx(m[:1], stash)))
    m.append(user("EVENT digest 2"))
    run(strategy.apply(Ctx(m, stash)))
    assert placeholder(m[1]).startswith("[Offloaded assistant message from turn 1")


def test_short_text_is_never_offloaded(stash):
    strategy = TaskAwareOffload(FakeDecider(policy(rel=0.0)), protect_turns=0)
    m = [user("hello"), assistant("Hi! How can I help?")]
    run(strategy.apply(Ctx(m[:1], stash)))
    m.append(user("thanks"))
    run(strategy.apply(Ctx(m, stash)))
    assert m[1]["content"][0]["text"] == "Hi! How can I help?"


def test_retrieved_content_is_offloaded_again_under_the_original_ref(stash):
    strategy = TaskAwareOffload(FakeDecider(policy()), protect_turns=0)
    m = [
        user("EVENT question: what was on INV-4471?"),
        tool_call("tu_r", "retrieve_context", {"reference": "tu_a_0"}),
        tool_result("tu_r", BIG),
        assistant("Line 4: $27.00."),
        user("EVENT heartbeat"),
    ]
    run(strategy.apply(Ctx(m[:1], stash)))
    run(strategy.apply(Ctx(m, stash)))
    assert placeholder(m[2]).startswith("[Previously retrieved content") and placeholder(m[2]).endswith("[ref: tu_a_0]")


def test_decider_outage_changes_nothing(stash):
    decider = FakeDecider()
    decider.fail = True
    strategy = TaskAwareOffload(decider)
    messages = doc_turn("EVENT new exception EX-01", "tu_a") + [user("EVENT heartbeat")]
    snapshot = repr(messages)
    assert run(strategy.apply(Ctx(messages, stash))) is False
    assert repr(messages) == snapshot
    assert "simulated outage" in strategy.errors[0]


def test_overflow_is_left_to_emergency_truncation(stash):
    decider = FakeDecider()
    strategy = TaskAwareOffload(decider)
    assert run(strategy.apply(Ctx([user("hi")], stash, overflow=True))) is False
    assert decider.calls == []


def test_no_stash_means_no_offload():
    strategy = TaskAwareOffload(FakeDecider(policy()), protect_turns=0)
    messages = doc_turn("EVENT digest", "tu_a") + [user("EVENT heartbeat")]
    assert run(strategy.apply(Ctx(messages, None))) is False
    assert "json" in messages[2]["content"][0]["toolResult"]["content"][0]


def test_registers_with_strands_context_manager():
    from strands.experimental.context_manager import ContextManager, ContextStrategy

    strategy = TaskAwareOffload(FakeDecider())
    assert isinstance(strategy, ContextStrategy)
    ContextManager(strategies=[strategy])
