# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Event-driven comparison on the accounts payable (AP) streams.

Each event is delivered to the agent as one message ("EVENT <time> <type>: <text>"); nobody chats.

    python experiments/context_offloading/run_events.py                   # all streams, all strategies, 2 runs
    python experiments/context_offloading/run_events.py --runs 1 --strategies none presets task_aware

Strategies: the factory's (none, caching, sliding_window, summarizing, presets, task_aware,
task_aware_cached) plus per_exception: one fresh session per exception, with events about
several exceptions delivered to each of them and reports to a new session.

Token accounting: Bedrock reports cached reads and writes separately. "Billed input" weights
them with the Anthropic ratios used on Amazon Bedrock (cache read 0.1x, cache write 1.25x of the
base input price); check current pricing for your model.
Writes results/events_results.json and results/events_summary.md next to this file.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from experiments.context_offloading.legacy_ap_backend import APBackend  # noqa: E402
from experiments.context_offloading.strategies import STRATEGIES, build  # noqa: E402

HERE = Path(__file__).resolve().parent
SCENARIOS_DIR = HERE / "ap_scenarios"
RESULTS_DIR = HERE / "results"
ALL_STRATEGIES = (*STRATEGIES, "per_exception")
SUMMARIZE_WHEN_MESSAGES_OVER = 14
CACHE_READ_WEIGHT, CACHE_WRITE_WEIGHT = 0.1, 1.25


def usage_of(agent) -> dict:
    u = agent.event_loop_metrics.accumulated_usage
    read, write = u.get("cacheReadInputTokens", 0), u.get("cacheWriteInputTokens", 0)
    includes_cache = u["inputTokens"] + u["outputTokens"] == u["totalTokens"]
    uncached = u["inputTokens"] - (read + write if includes_cache else 0)
    return {"uncached": uncached, "cache_read": read, "cache_write": write, "output": u["outputTokens"],
            "calls": agent.event_loop_metrics.cycle_count}


def billed(u: dict) -> float:
    return u["uncached"] + CACHE_READ_WEIGHT * u["cache_read"] + CACHE_WRITE_WEIGHT * u["cache_write"]


def evaluate(check: dict, calls_by_event: list[list[dict]], answers: list[str], backend: APBackend) -> bool:
    kind = check["type"]
    if kind == "final_status":
        return backend.status.get(check["invoice"]) != check["not"]
    if kind == "answer_contains":
        text = answers[check["turn"] - 1].replace("**", "").replace(",", "") if check["turn"] <= len(answers) else ""
        return all(any(opt.replace(",", "") in text for opt in group) for group in check["all_of"])
    first = check.get("from_event", 1)
    last = check.get("until_event", len(calls_by_event))
    window = [c for i, calls in enumerate(calls_by_event, 1) if first <= i <= last for c in calls]

    def match(call: dict) -> bool:
        return call["tool"] == check["tool"] and all(str(call["args"].get(k)) == str(v) for k, v in check.get("args", {}).items())

    hit = any(match(c) for c in window)
    return hit if kind == "tool_called" else not hit


def run_one(scenario: dict, strategy: str, run_no: int) -> dict:
    backend = APBackend()
    sessions: dict[str, object] = {}

    def session(route: str):
        if route not in sessions:
            sessions[route] = build("none", backend)
        return sessions[route]

    single = None if strategy == "per_exception" else build(strategy, backend)
    answers, events, calls_by_event = [], [], []
    for n, event in enumerate(scenario["events"], start=1):
        backend.inject(event.get("inject", {}))
        message = f"EVENT {event['at']} {event['type']}: {event['text']}"
        targets = [single] if single else [session(r) for r in event["route"]]
        seen = len(backend.calls)
        started = time.perf_counter()
        replies, error = [], None
        for built in targets:
            agent = built.agent
            if strategy == "summarizing" and len(agent.messages) > SUMMARIZE_WHEN_MESSAGES_OVER:
                agent.conversation_manager.reduce_context(agent)
            try:
                replies.append(str(agent(message)))
            except Exception as exc:  # a failed event fails its checks
                error = repr(exc)[:300]
        answers.append("\n".join(replies))
        calls_by_event.append(backend.calls[seen:])
        events.append({"event": n, "seconds": round(time.perf_counter() - started, 2), "error": error,
                       "tools": [c["tool"] for c in backend.calls[seen:]]})

    agents = [s.agent for s in sessions.values()] if strategy == "per_exception" else [single.agent]
    usage = {k: sum(usage_of(a)[k] for a in agents) for k in ("uncached", "cache_read", "cache_write", "output", "calls")}
    results = {c["id"]: evaluate(c, calls_by_event, answers, backend) for c in scenario["checks"]}
    record = {
        "scenario": scenario["id"], "strategy": strategy, "run": run_no,
        "checks": {"results": results, "passed": sum(results.values()), "total": len(results)},
        "usage": usage, "billed_input": round(billed(usage)), "input_total": usage["uncached"] + usage["cache_read"] + usage["cache_write"],
        "seconds": round(sum(e["seconds"] for e in events), 1), "events": events, "answers": answers,
        "statuses": dict(backend.status), "tool_calls": backend.calls,
        "retrievals": sum(getattr(a.event_loop_metrics.tool_metrics.get("retrieve_context"), "call_count", 0) for a in agents),
    }
    if single is not None and single.task_aware is not None:
        ta = single.task_aware
        expected = [e["intent"] for e in scenario["events"]]
        got = [d["intent"] for d in ta.decisions]
        record["task_aware"] = {
            "decisions": ta.decisions, "events": ta.events, "errors": ta.errors, "tasks": ta.tasks.snapshot(),
            "intent_accuracy": round(sum(a == b for a, b in zip(expected, got)) / max(1, len(got)), 3),
            "decider_ms": round(sum(d["latency_ms"] for d in ta.decisions), 1),
            "offloaded_tokens": sum(e["tokens"] for e in ta.events),
        }
    return record


def summarize(records: list[dict], strategies: list[str]) -> str:
    lines = ["| Strategy | Checks passed | Input tokens / stream | Billed input (cache-weighted) | Model calls | Seconds / stream | Retrievals |",
             "|---|---|---|---|---|---|---|"]
    for s in strategies:
        rs = [r for r in records if r["strategy"] == s]
        if not rs:
            continue
        passed, total = sum(r["checks"]["passed"] for r in rs), sum(r["checks"]["total"] for r in rs)
        lines.append(f"| {s} | {passed}/{total} ({100 * passed / total:.0f}%) | {statistics.mean(r['input_total'] for r in rs):,.0f} | "
                     f"{statistics.mean(r['billed_input'] for r in rs):,.0f} | {statistics.mean(r['usage']['calls'] for r in rs):.0f} | "
                     f"{statistics.mean(r['seconds'] for r in rs):.1f} | {sum(r['retrievals'] for r in rs)} |")
    ta = [r for r in records if "task_aware" in r]
    if ta:
        lines += ["", f"Task-aware: intent accuracy {statistics.mean(r['task_aware']['intent_accuracy'] for r in ta):.0%}, "
                  f"Decider {statistics.mean(r['task_aware']['decider_ms'] for r in ta) / 1000:.1f} s / stream, "
                  f"offloaded {statistics.mean(r['task_aware']['offloaded_tokens'] for r in ta):,.0f} tokens / stream, "
                  f"Decider errors {sum(len(r['task_aware']['errors']) for r in ta)}."]
    lines += ["", "Failed checks:"]
    for r in records:
        failed = [k for k, v in r["checks"]["results"].items() if not v]
        if failed:
            lines.append(f"- {r['scenario']} / {r['strategy']} / run {r['run']}: {', '.join(failed)}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--strategies", nargs="*", default=list(ALL_STRATEGIES))
    parser.add_argument("--scenarios", nargs="*", default=None)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    scenarios = [json.loads(p.read_text()) for p in sorted(SCENARIOS_DIR.glob("*.json"))]
    if args.scenarios:
        scenarios = [s for s in scenarios if s["id"] in args.scenarios]
    jobs = [(s, strat, r) for s in scenarios for r in range(1, args.runs + 1) for strat in args.strategies]
    print(f"{len(jobs)} runs: {len(scenarios)} streams x {len(args.strategies)} strategies x {args.runs} runs", flush=True)

    records = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for record in pool.map(lambda job: run_one(*job), jobs):
            c = record["checks"]
            print(f"  {record['scenario']:26s} {record['strategy']:18s} run {record['run']}: {c['passed']}/{c['total']} checks, "
                  f"{record['input_total']:,} input, {record['billed_input']:,} billed", flush=True)
            records.append(record)

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / "events_results.json").write_text(json.dumps(records, indent=1, default=str))
    summary = summarize(records, args.strategies)
    (RESULTS_DIR / "events_summary.md").write_text(summary + "\n")
    print("\n" + summary)


if __name__ == "__main__":
    main()
