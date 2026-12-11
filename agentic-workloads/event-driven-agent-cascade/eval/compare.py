# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Replay the AP week through the cascade (or an all-Claude agent) and check the outcome.

    python eval/compare.py                               # local: cascade vs all-Claude, 2 runs each
    python eval/compare.py --runs 1 --modes cascade      # local cascade only
    python eval/compare.py --target cloud --runs 1       # cloud: events -> SQS -> Lambda -> AgentCore

Local needs Claude on Amazon Bedrock and a Strands Decider server (DECIDER_URL). Cloud needs the stack
from infra/ deployed (reads its outputs from CloudFormation). Each run uses a fresh run_id; the mock data is
seeded once. Results go to eval/results/.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STREAMS_DIR = ROOT / "eval" / "events"
RESULTS_DIR = ROOT / "eval" / "results"
MODES = ("llm_only", "cascade")
CACHE_READ_WEIGHT, CACHE_WRITE_WEIGHT = 0.1, 1.25


def usage_of(agents) -> dict:
    """Claude calls and input tokens across agents, with cached tokens weighted by price."""
    total = {"model_calls": 0, "input_total": 0, "billed_input": 0.0}
    for agent in agents:
        u = agent.event_loop_metrics.accumulated_usage
        read, write = u.get("cacheReadInputTokens", 0), u.get("cacheWriteInputTokens", 0)
        includes_cache = u["inputTokens"] + u["outputTokens"] == u["totalTokens"]
        uncached = u["inputTokens"] - (read + write if includes_cache else 0)
        total["model_calls"] += agent.event_loop_metrics.cycle_count
        total["input_total"] += uncached + read + write
        total["billed_input"] += uncached + CACHE_READ_WEIGHT * read + CACHE_WRITE_WEIGHT * write
    total["billed_input"] = round(total["billed_input"])
    return total


def evaluate(stream: dict, statuses: dict, calls: list[dict], answers: list[str]) -> dict:
    """Run the stream's checks (final statuses, ordering of actions, report contents) against a run's results."""
    index = {e["id"]: n for n, e in enumerate(stream["events"], 1)}
    results = {}
    for c in stream["checks"]:
        if c["type"] == "final_status":
            s = statuses.get(c["invoice"], "open")
            ok = s == c["is"] if "is" in c else s != c["not"]
        elif c["type"] == "answer_contains":
            text = answers[c["turn"] - 1].replace("**", "").replace(",", "")
            ok = all(any(opt in text for opt in group) for group in c["all_of"])
        else:
            window = [x for x in calls if index.get(x.get("event"), 0) <= c.get("until_event", 10**6)]
            hit = any(x["tool"] == c["tool"] and all(str(x["args"].get(k)) == str(v) for k, v in c["args"].items()) for x in window)
            ok = not hit if c["type"] == "tool_not_called" else hit
        results[c["id"]] = ok
    return {"results": results, "passed": sum(results.values()), "total": len(results)}


def route_ok(expected: dict, layer: str, answer) -> bool:
    """Did an event go to the layer (and answer) its label expects?"""
    if "acceptable" in expected:
        return layer in expected["acceptable"] or f"decider:{answer}" in expected["acceptable"]
    return expected["layer"] == layer and ("answer" not in expected or expected["answer"] == answer)


def routing_summary(stream: dict, activity: list[dict]) -> dict:
    """Events per layer, routing accuracy, misrouted events and Decider time for one run."""
    by_event = {a["event_id"]: a for a in activity}
    rows = [(e, by_event.get(e["id"], {"layer": "missing", "answer": None})) for e in stream["events"]]
    ok = [route_ok(e["expected"], a["layer"], a["answer"]) for e, a in rows]
    return {
        "layers": {k: sum(a["layer"] == k for _, a in rows) for k in ("code", "decider", "llm")},
        "routing_accuracy": round(sum(ok) / len(ok), 3),
        "misrouted": [{"event": e["id"], "layer": a["layer"], "answer": a["answer"], "confidence": a.get("confidence"),
                       "expected": e["expected"]} for (e, a), good in zip(rows, ok) if not good],
        "decider_calls": sum(1 for _, a in rows if a.get("decider_ms")),
        "decider_ms": round(sum(a.get("decider_ms") or 0 for _, a in rows), 1),
    }


# ---------------------------------------------------------------------- local

def run_local(stream: dict, mode: str, run_no: int) -> dict:
    """Replay the week in this process, through the cascade or an all-Claude agent; return the run's results."""
    from accounts_payable.ap_system import InMemoryAPSystem
    from accounts_payable.claude_agent import build_agent
    from cascade import CascadeRouter

    ap = InMemoryAPSystem(run_id=f"local-{uuid.uuid4().hex[:8]}")
    sessions: dict[str, object] = {}

    def claude(vendor: str):
        """One Claude agent per vendor, created on first use."""
        if vendor not in sessions:
            sessions[vendor] = build_agent(ap, caching=True)
        return sessions[vendor]

    cascade = CascadeRouter(ap, escalate=lambda message, vendor: str(claude(vendor)(message))) if mode == "cascade" else None
    answers, started_all = [], time.perf_counter()
    for event in stream["events"]:
        try:
            if cascade:
                out = cascade.handle(event)
                answers.append(out.reply or "; ".join(out.actions))
            else:
                ap.set_clock(event["at"])
                ap.begin_event(event["id"], event["type"], event.get("invoice_ids", ()))
                answers.append(str(claude("all")(f"EVENT {event['at']} {event['type']}: {event['text']}")))
        except Exception as exc:  # a failed event fails its checks
            answers.append(f"ERROR {exc!r}"[:300])
    record = {"stream": stream["id"], "target": "local", "mode": mode, "run": run_no, "run_id": ap.run_id,
              "checks": evaluate(stream, ap.statuses(), ap.calls(), answers), "claude": usage_of(sessions.values()),
              "seconds": round(time.perf_counter() - started_all, 1), "statuses": ap.statuses(), "answers": answers}
    if cascade:
        record["cascade"] = routing_summary(stream, ap.activity())
        record["activity"] = ap.activity()
    return record


# ---------------------------------------------------------------------- cloud

def run_cloud(stream: dict, run_no: int, timeout_s: int = 1800) -> dict:
    """Send the week to the deployed stack (SQS FIFO, one message group per run) and wait for every outcome."""
    from accounts_payable.ap_system_dynamodb import DynamoAPSystem, stack_outputs
    from cascade import aws

    outputs = stack_outputs()
    sqs = aws.client("sqs")
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    started = time.perf_counter()
    for event in stream["events"]:  # FIFO: one message group per run keeps events in order
        sqs.send_message(QueueUrl=outputs["EventQueueUrl"], MessageBody=json.dumps({"run_id": run_id, "event": event}),
                         MessageGroupId=run_id, MessageDeduplicationId=f"{run_id}-{event['id']}")
    ap = DynamoAPSystem(run_id=run_id, table_name=outputs["RunStateTableName"], bucket=outputs["ReferenceBucketName"])
    while len(ap.activity()) < len(stream["events"]):
        if time.perf_counter() - started > timeout_s:
            break
        time.sleep(10)
        print(f"    {run_id}: {len(ap.activity())}/{len(stream['events'])} events processed", flush=True)
    activity = ap.activity()
    by_event = {a["event_id"]: a for a in activity}
    usage = ap.llm_usage()
    read, write = sum(u.get("cache_read", 0) for u in usage), sum(u.get("cache_write", 0) for u in usage)
    included = all(u.get("input_tokens", 0) + u.get("output_tokens", 0) == u.get("total_tokens", -1) for u in usage)
    uncached = sum(u.get("input_tokens", 0) for u in usage) - (read + write if included else 0)
    claude = {"model_calls": sum(u.get("model_calls", 0) for u in usage), "input_tokens_total": uncached + read + write,
              "input_total": uncached + read + write,
              "billed_input": round(uncached + CACHE_READ_WEIGHT * read + CACHE_WRITE_WEIGHT * write)}
    answers = [by_event.get(e["id"], {}).get("reply") or "; ".join(by_event.get(e["id"], {}).get("actions", [])) for e in stream["events"]]
    return {"stream": stream["id"], "target": "cloud", "mode": "cascade", "run": run_no, "run_id": run_id,
            "checks": evaluate(stream, ap.statuses(), ap.calls(), answers), "claude": claude, "seconds": round(time.perf_counter() - started, 1),
            "statuses": ap.statuses(), "answers": answers, "cascade": routing_summary(stream, activity), "activity": activity}


# ---------------------------------------------------------------------- report

def summarize(records: list[dict]) -> str:
    """Results table and misrouted events, as markdown."""
    lines = ["| Target | Mode | Checks passed | Claude model calls | Billed Claude input (cache-weighted) | Decider calls | Seconds |",
             "|---|---|---|---|---|---|---|"]
    for target in ("local", "cloud"):
        for mode in MODES:
            rs = [r for r in records if r["target"] == target and r["mode"] == mode]
            if not rs:
                continue
            passed, total = sum(r["checks"]["passed"] for r in rs), sum(r["checks"]["total"] for r in rs)
            calls = f"{statistics.mean(r['claude']['model_calls'] for r in rs):.0f}" if "claude" in rs[0] else "n/a"
            billed = f"{statistics.mean(r['claude']['billed_input'] for r in rs):,.0f}" if "claude" in rs[0] else "n/a"
            dec = f"{statistics.mean(r['cascade']['decider_calls'] for r in rs):.0f}" if mode == "cascade" else "0"
            lines.append(f"| {target} | {mode} | {passed}/{total} | {calls} | {billed} | {dec} | {statistics.mean(r['seconds'] for r in rs):.1f} |")
    for r in records:
        if "cascade" in r:
            c = r["cascade"]
            lines.append(f"\n{r['target']} cascade run {r['run']}: routing {c['routing_accuracy']:.0%}; code {c['layers']['code']}, "
                         f"Decider {c['layers']['decider']}, Claude {c['layers']['llm']}")
            lines += [f"- misrouted {m['event']}: got {m['layer']}/{m['answer']} ({m['confidence']}), expected {m['expected']}" for m in c["misrouted"]]
    failed = [f"- {r['target']} {r['mode']} run {r['run']}: {', '.join(k for k, v in r['checks']['results'].items() if not v)}"
              for r in records if r["checks"]["passed"] < r["checks"]["total"]]
    return "\n".join(lines + ["", "Failed checks:"] + (failed or ["none"]))


def main() -> None:
    """Command-line entry point: run, print and save the comparison."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", choices=("local", "cloud"), default="local")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--modes", nargs="*", default=list(MODES))
    args = parser.parse_args()
    stream = json.loads((STREAMS_DIR / "ap_week.json").read_text())
    if args.target == "cloud":
        records = [run_cloud(stream, r) for r in range(1, args.runs + 1)]
    else:
        jobs = [(m, r) for r in range(1, args.runs + 1) for m in args.modes]
        with ThreadPoolExecutor(max_workers=4) as pool:
            records = list(pool.map(lambda j: run_local(stream, *j), jobs))
    for r in records:
        print(f"  {r['target']} {r['mode']} run {r['run']}: {r['checks']['passed']}/{r['checks']['total']} checks", flush=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (RESULTS_DIR / f"cascade_{args.target}_results.json").write_text(json.dumps(records, indent=1, default=str))
    summary = summarize(records)
    (RESULTS_DIR / f"cascade_{args.target}_summary.md").write_text(summary + "\n")
    print("\n" + summary)


if __name__ == "__main__":
    main()
