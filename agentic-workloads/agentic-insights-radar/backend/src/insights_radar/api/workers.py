# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Background Lambda entrypoints.

* ``sweep``: EventBridge every 5 minutes. Dispatches due modules, runs radar autopilot, refreshes
  knowledge-base ingestion status.
* ``invoke``: Step Functions ``.waitForTaskToken`` task. Starts the module runtime session and
  returns immediately; the runtime reports success/failure with the task token itself, so a run can
  outlive any Lambda timeout (the internal radar's D2N-014 pattern).
* ``finalize``: Step Functions task. Records the terminal run state and charges the budget.
* ``index``: EventBridge every minute. Drains the graph's change outbox into OpenSearch Serverless.
  Embedding calls are deliberately not gated by the kill switch: search and the graph must keep
  working while GenAI is paused.
* ``seed``: CDK trigger on deploy. Creates missing built-in modules (never overwrites edits).
* ``digest_schedule``: EventBridge every 15 minutes. Queues the digest deliveries that are due.
* ``digest_send``: the digest queue, one message at a time. Builds and sends one delivery.
* ``digest_feedback``: SNS from the SES configuration set. Suppresses a delivery on a bounce or complaint.

With digest delivery switched off (the default) the three digest functions do nothing.
"""

from __future__ import annotations

import functools
import json
import logging
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast

from botocore.exceptions import ClientError, CredentialRetrievalError, ParamValidationError

from insights_radar.api.context import AppContext, Settings
from insights_radar.core.clock import parse_iso
from insights_radar.core.dynamo import MigrationLedger
from insights_radar.core.errors import (
    ConcurrentWriteError,
    DomainError,
    GenAiDisabledError,
    SeedBundleError,
    SeedFailedError,
    ServiceUnavailableError,
    ValidationError,
)
from insights_radar.core.fetch import SafeFetcher
from insights_radar.core.tokens import TokenUsage
from insights_radar.core.urls import UrlGuard
from insights_radar.graph.indexer import (
    RETRY_BATCH,
    IndexChecks,
    IndexLease,
    IndexReport,
    OutboxIndexer,
    Reindexer,
)
from insights_radar.graph.legacy import run_import
from insights_radar.graph.model import Node
from insights_radar.graph.moderation import SWEEP_SECONDS, NodeRemoval, run_entity_ids
from insights_radar.graph.registry import CONCLUSIONS, EVIDENCE, EdgeType
from insights_radar.graph.sample import SampleData
from insights_radar.graph.search import TitanEmbedder
from insights_radar.insights.delivery_runner import MAX_REQUEUES, Feedback, Queued, parse_message
from insights_radar.insights.delivery_transport import TransientDeliveryError
from insights_radar.modules.repository import RunStatus
from insights_radar.modules.skills import DEFAULT_SKILLS
from insights_radar.modules.watch import CheckResult, SourceWatcher, SweepRefused, error_code, transient
from insights_radar.product.crawler import DocsCrawler
from insights_radar.profile.repository import READ_ERRORS
from insights_radar.seed.bundle import Seeder, SeedResult, _error_code, _transient, error_text, parse_bundle

log = logging.getLogger()
log.setLevel(logging.INFO)


@functools.cache
def _ctx() -> AppContext:
    return AppContext(Settings.from_env())


# Seconds of the seed's time kept back when a migration decides whether to read another page.
SEED_RESERVE_SECONDS = 60
# How far autopilot follows SUPPORTS edges from a cited conclusion to the evidence underneath it
# (a trend supported by signals supported by evidence is two hops).
SUPPORT_HOPS = 2
# Failed nodes one manual {"reindex": "failed"} retries: about a second each, well inside the function's timeout.
MANUAL_RETRY_PAGE = 200


def _evidence_site(node: Node) -> str | None:
    """The site a piece of evidence corroborates from, or None when it does not count: a module's
    evidence counts only when its run really fetched the page (one injected run could otherwise record
    two "sites" it never read, SR2-02), and the sample graph's evidence has fixed, published ids and
    corroborates nothing (B3-012). Evidence a person recorded counts as it is."""
    if node.type not in EVIDENCE or not node.evidence_url or SampleData.is_sample(node.id):
        return None
    if node.created_by.startswith("module:") and not node.fetched:
        return None
    return UrlGuard.site(node.evidence_url)


def _usable_evidence(c: Any) -> Callable[[list[str]], dict[str, frozenset[str]]]:
    """The ids an unattended radar apply may rely on, mapped to the sites they rest on.

    Only evidence and conclusions count, not any node that happens to exist: an entity, or a content
    draft, satisfied the old existence check, so a prompt-injected curator could cite an unrelated
    topic. A conclusion (signal, trend, gap, insight) is a module's own word, not a site: it counts
    only through the usable evidence it SUPPORTS, so two conclusions drawn from one injected page are
    not two sites (B3-004). The sites let ``autopilot_tick`` require corroboration from more than one.
    """

    def supported(root: Node) -> frozenset[str]:
        sites: set[str] = set()
        frontier, seen = [root.id], {root.id}
        for _ in range(SUPPORT_HOPS):
            targets = [
                e.target
                for node_id in frontier
                for e in c.graph.edges(node_id, direction="out", edge=EdgeType.SUPPORTS)
                if e.target not in seen
            ]
            seen.update(targets)
            frontier = []
            for node in c.graph.get_many(targets).values():
                site = _evidence_site(node)
                if site:
                    sites.add(site)
                elif node.type in CONCLUSIONS:
                    frontier.append(node.id)
            if not frontier:
                break
        return frozenset(sites)

    def check(ids: list[str]) -> dict[str, frozenset[str]]:
        out: dict[str, frozenset[str]] = {}
        for node_id, node in c.graph.get_many(ids).items():
            site = _evidence_site(node)
            sites = frozenset({site}) if site else supported(node) if node.type in CONCLUSIONS else frozenset()
            if sites:
                out[node_id] = sites
        return out

    return check


def _autopilot(c: Any) -> dict[str, int]:
    """Autopilot, held entirely while GenAI is switched off: an admin who pulls the andon because the
    curator looks prompt-injected must not have its proposals applied on the next sweep (B3-006)."""
    paused = not c.modules.andon().genai_enabled
    result: dict[str, int] = c.radars.autopilot_tick(usable_evidence=_usable_evidence(c), audit=c.audit, paused=paused)
    return result


def _report_andon(c: Any) -> bool:
    """Whether GenAI is switched off, published every sweep as ``GenAiDisabled`` (1 or 0) for the
    ``GenAiDisabled`` alarm, the internal radar's andon-currently-pulled gauge. The admin route audits a
    switch, but a direct write to the operations table leaves no other trace, so the alarm stays raised
    for as long as the switch is off, however it was turned off. A state that cannot be read, for any
    reason, counts as off, as every reader of it does (the internal radar publishes nothing then): the
    sweep reports it first, before steps that can use up its time."""
    try:
        disabled = not c.modules.andon().genai_enabled
    except Exception:
        log.exception(json.dumps({"event": "sweep.andon_unreadable"}))
        disabled = True
    if c.settings.metrics_namespace:
        # A metric that cannot be published is logged, and the sweep still reports the state it read in its
        # result; the autopilot step reads the switch itself (code review f9f0706a L1, 6be327b4 NIT).
        try:
            _emit_metric(c.settings.metrics_namespace, c.clock.now(), "GenAiDisabled", 1 if disabled else 0, "Count")
        except Exception:
            log.exception(json.dumps({"event": "sweep.andon_unpublished"}))
    return disabled


def sweep(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    """Each step is isolated: one broken radar, an unreachable knowledge base or a failing crawl
    request used to abort the whole sweep, so module dispatch, the status refresh and the crawls all
    stopped with it. Module dispatch is a step like the others (B3-024)."""
    c = ctx or _ctx()
    disabled = _step(_report_andon, "andon", c)
    decisions = [
        {"module": d.module, "dispatched": d.dispatched, "reason": d.reason}
        for d in _step(c.module_service.sweep, "modules") or []
    ]
    autopilot = _step(_autopilot, "autopilot", c)
    refreshed = _step(_refresh_products, "products", c)
    crawls = _step(_request_crawls, "crawls", c)
    abandoned = _step(_sweep_uploads, "uploads", c)
    deleted = _step(_graph_deletes, "graph_deletes", c, context)
    # Create idempotency keys past their window (a DynamoDB TTL did this before the graph moved to Neptune).
    expired = _step(c.graph.expire_dedupes, "dedupes")
    out = {
        "modules": decisions,
        "autopilot": autopilot or {},
        "documents_marked": refreshed or 0,
        "crawls": crawls or 0,
        "abandoned_uploads": abandoned or 0,
        "nodes_deleted": deleted or 0,
        "dedupes_expired": expired or 0,
        # A failed andon step returns None: report it as off, like a state that cannot be read, so the
        # result stays a bool (code review d6305c02 N2).
        "genai_disabled": disabled is not False,
    }
    log.info(
        json.dumps(
            {
                "event": "sweep",
                **{k: v for k, v in out.items() if k != "modules"},
                "dispatched": [d["module"] for d in decisions if d["dispatched"]],
            }
        )
    )
    return out


def _step(fn: Callable[..., Any], name: str, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except Exception:
        log.exception(json.dumps({"event": "sweep.step_failed", "step": name}))
        return None


def _refresh_products(c: Any) -> int:
    if c.knowledge is None:
        return 0
    status, started = c.knowledge.source_status()
    c.products.retry_owed_ingestion(status)
    refreshed = 0
    for p in c.products.list_all():
        # The sweep already has the ingestion status: passing it in saves a control-plane call per
        # product every five minutes.
        c.products.refresh_status(p.id, (status, started))
        refreshed += c.products.mark_documents_indexed(p.id, status, started)
    return refreshed


# What the steps after the graph deletes need of the Sweep function's time (code review c71b334 #2).
# More than one Neptune read timeout (30 s), as a call started just before the budget ends can take that long
# (code review 83214ad #4).
SWEEP_RESERVE_SECONDS = 45.0


def _graph_deletes(c: Any, context: Any = None) -> int:
    seconds = SWEEP_SECONDS
    if context is not None:  # the steps before it already used part of the function's time
        seconds = min(seconds, context.get_remaining_time_in_millis() / 1000 - SWEEP_RESERVE_SECONDS)
    if seconds <= 0:
        log.warning(json.dumps({"event": "sweep.graph_deletes_skipped", "reason": "out of time"}))
        return 0
    return NodeRemoval.of(c).sweep(c.audit, seconds=seconds)


def _sweep_uploads(c: Any) -> int:
    return int(c.products.sweep_expired_uploads())


def _request_crawls(c: Any) -> int:
    crawls = c.products.due_for_crawl()  # after the refresh, so finished crawls count as finished
    for product_id in crawls:
        _step(c.products.request_crawl, f"crawl:{product_id}", product_id)
    return len(crawls)


def _not_started(err: Exception) -> bool:
    """Whether an invoke error proves the run never started: the kill switch, a request botocore
    refused before sending it, or a 4xx answer from AgentCore (refused, throttled, invalid)."""
    if isinstance(err, (GenAiDisabledError, ParamValidationError)):
        return True
    if isinstance(err, ClientError):
        status = int(err.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
        return 400 <= status < 500
    return False


def invoke(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    c = ctx or _ctx()
    payload = dict(event["payload"])
    payload["task_token"] = event["task_token"]
    try:
        c.module_service.ensure_genai()
        session_id = f"{payload['module']['slug']}-{payload['run_id']}".ljust(40, "0")[:100]
        res = c.client("bedrock-agentcore").invoke_agent_runtime(
            agentRuntimeArn=event["runtime_arn"],
            runtimeSessionId=session_id,
            qualifier="DEFAULT",
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
    except Exception as err:
        if not _not_started(err):
            # A timeout or a 5xx proves nothing: the runtime starts the run in a background thread
            # before it answers, so a slow answer can follow an accepted run. Finalizing it CANCELLED
            # released its hold while the agent kept spending (CR2-15). The step's own failure
            # handling, the heartbeat and the task timeout settle it, with the hold still charged.
            raise
        # Nothing ran: the kill switch was pulled between start and invoke, or AgentCore refused the
        # request. Finalize as cancelled with no usage so the whole hold goes back; it used to stay
        # charged as "unreported", so pulling the andon during an incident closed every queued
        # module's budget for the rest of the UTC day although nothing had run.
        _step(
            c.module_service.finalize,
            "not_started",
            payload["module"]["slug"],
            payload["run_id"],
            RunStatus.CANCELLED,
            TokenUsage(0, 0, 0, 0),
            error=f"not started: {type(err).__name__}",
            not_started=True,
        )
        if isinstance(err, GenAiDisabledError):
            # The kill switch is not a fault: fail the task with its own error, which the workflow ends
            # quietly, instead of raising (InvokeErrors) into RunErrored (RunsFailed) (CTR HC-011 follow-up).
            c.client("stepfunctions").send_task_failure(
                taskToken=event["task_token"],
                error="GenAiDisabled",
                cause="the GenAI kill switch was on; the run was not started",
            )
            return {"accepted": False, "reason": "genai_disabled"}
        raise
    body = res.get("response")
    text = body.read().decode("utf-8")[:2000] if hasattr(body, "read") else str(body)[:2000]
    log.info(
        json.dumps(
            {
                "event": "runtime_invoked",
                "module": payload["module"]["slug"],
                "run": payload["run_id"],
                "status": res.get("statusCode"),
            }
        )
    )
    return {"accepted": True, "response": text}


def finalize(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    c = ctx or _ctx()
    result = event.get("result") or {}
    error = event.get("error")
    usage_raw = result.get("usage") or {}
    counts = [
        _count(usage_raw.get(k, 0) if isinstance(usage_raw, dict) else None)
        for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    ]
    malformed = any(c is None for c in counts)
    # A malformed report counts as no report (the run's hold stays charged) instead of a ValueError that
    # left the run RUNNING, holding its slot and budget for hours.
    usage = TokenUsage(0, 0, 0, 0) if malformed else TokenUsage(*(c or 0 for c in counts))
    message: str | None
    if malformed:
        error = error or "the runtime reported malformed usage"
    if error:
        status = RunStatus.FAILED
        message = (
            str(error.get("Cause") or error.get("Error") or "run failed") if isinstance(error, dict) else str(error)
        )
    else:
        try:
            status = RunStatus(result.get("status", "succeeded"))
        except ValueError:
            status = RunStatus.FAILED
        raw_error = result.get("error")
        message = str(raw_error) if raw_error else None
    calls = result.get("model_calls")
    run = c.module_service.finalize(
        event["module"],
        event["run_id"],
        status if status.terminal else RunStatus.FAILED,
        usage,
        str(result.get("summary", ""))[:4000],
        message,
        _count(result.get("nodes_written", 0)) or 0,
        # The runtime's count of model calls: 0, in a clean report, proves a run with no usage spent nothing.
        no_model_calls=not error and _count(calls) == 0,  # error: the step failed, or the usage was malformed
        # The entities the run created and named in no later write; finalize removes the unlinked ones only for
        # a run that ended early. A step that failed outright (a timeout, a crash before the report) sends no list.
        created_entities=_created_entities(result.get("created_entities")),
    )
    return run.to_public()


# The runtime report's entity ids, validated as the cancel path's report is (``run_cleanup``).
_created_entities = run_entity_ids


def _count(value: Any) -> int | None:
    """A non-negative token or node count from the runtime's report; None when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, 10**12)


def index(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    """Scheduled every minute: drain the graph's outbox into the search index (the internal radar's sync-os).
    Invoked by hand with ``{"reindex": "failed"}`` it re-indexes the nodes that failed, and with
    ``{"reindex": "all", "cursor": ...}`` every node, a page at a time (CTR HC-106)."""
    c = ctx or _ctx()
    reindexer: Reindexer | None = None
    indexer = OutboxIndexer(
        c.graph,
        c.search_index,
        TitanEmbedder(c.client("bedrock-runtime")),
        on_failure=lambda node_id: reindexer.record_failure(node_id) if reindexer else None,
        checks=IndexChecks(c.ops_table),
    )
    reindexer = Reindexer(c.ops_table, c.graph, indexer)
    mode = event.get("reindex")
    lease = IndexLease(c.ops_table)
    if mode is not None:
        cursor = event.get("cursor")
        if mode not in ("failed", "all"):
            raise ValueError('reindex must be "failed" or "all"')
        if cursor is not None and not isinstance(cursor, str):
            raise ValueError("cursor must be the string a previous reindex returned")
        # A reindex by hand takes the same lease as the schedule, so the two never embed the same nodes at
        # once (code review 16ba76e #3): while a run holds it, nothing is done and the same call is made again.
        if not lease.acquire():
            log.info(json.dumps({"event": "reindex", "mode": mode, "busy": True}))
            # "more": a loop on it keeps going rather than stop with nothing done (code review 8265409 #6).
            busy_out: dict[str, Any] = {"indexed": 0, "failed": [], "busy": True, "more": True}
            busy_out["cursor"] = cursor
            return busy_out
        try:
            # A page at a time, with a cursor of its own like "all": an unbounded pass could outrun the function's
            # timeout and hold the lease from the scheduled drain (code review 7605021 #2), and the scheduled
            # retry's cursor made a pass that skips records or never ends (code review 36182c1 #1).
            out = reindexer.failed_page(cursor, MANUAL_RETRY_PAGE) if mode == "failed" else reindexer.all(cursor)
        finally:
            lease.release()
        log.info(
            json.dumps({"event": "reindex", "mode": mode, "indexed": out["indexed"], "failed": len(out["failed"])})
        )
        # Every answer says whether to call again, not only the busy one: a loop on "more" otherwise stops after
        # the first page that ran (code review 796c837 #1).
        out["more"] = out.get("cursor") is not None
        return out
    report = IndexReport()
    retried, still_failed = 0, 0
    busy = not lease.acquire()
    if busy:  # another run is still draining (code review 6652653 #2): it does the work; this one reports
        # Either another run holds it, or the write failed (logged with its error by acquire): code review
        # 204a46b #2.
        log.info("the index lease was not taken (another run holds it, or the write failed); this run only reports")
    else:
        try:
            # The retry after the drain stops by the run's deadline (code review 91ec5f0 #1, 89e99d0 #3).
            stop = reindexer.deadline()
            report = indexer.drain()
            # The nodes earlier runs could not index get another try every run (code review 436ea04 #1): a
            # passing error heals on its own rather than leaving the node out of search until someone reindexes.
            try:
                again = reindexer.failed(RETRY_BATCH, skip=frozenset(report.failed_ids), stop=stop)
                retried, still_failed = int(again["indexed"]), len(again["failed"])
            except Exception:  # the drain's report must still go out
                log.exception("could not retry the failed nodes")
        finally:
            lease.release()
    now = c.clock.now()
    backlog: float | None
    try:
        oldest = c.graph.oldest_change_at()
        backlog = max(0.0, (now - parse_iso(oldest)).total_seconds()) if oldest else 0.0
    except Exception:  # the work is done: the report goes out, and a missing metric breaches the alarm
        log.exception("could not read the oldest pending change")
        backlog = None
    summary: dict[str, Any] = {
        "indexed": report.indexed,
        "reused": report.reused,
        "deleted": report.deleted,
        "skipped": report.skipped,
        "settled": report.settled,
        "failed": len(report.failed_ids),
        "retried": retried,
        "still_failed": still_failed,
        "backlog_seconds": round(backlog) if backlog is not None else None,
        "busy": busy,
    }
    log.info(json.dumps({"event": "index", **summary}))
    if c.settings.metrics_namespace and backlog is not None:
        _emit_backlog(c.settings.metrics_namespace, now, backlog)
    return summary


def _emit_backlog(namespace: str, now: datetime, seconds: float) -> None:
    """How far the search index is behind the graph, as ``OutboxAgeSeconds`` (the ``IndexerBacklog`` alarm)."""
    _emit_metric(namespace, now, "OutboxAgeSeconds", round(seconds), "Seconds")


def _emit_metric(namespace: str, now: datetime, name: str, value: int, unit: str) -> None:
    """One embedded metric: a line of its own on stdout, which CloudWatch Logs turns into the metric."""
    sys.stdout.write(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(now.timestamp() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": namespace,
                            "Dimensions": [[]],
                            "Metrics": [{"Name": name, "Unit": unit}],
                        }
                    ],
                },
                name: value,
            }
        )
        + "\n"
    )
    sys.stdout.flush()


def watch(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    """Scheduled: check every enabled source of every enabled Scout-template module for new items. Deterministic
    (no model, no GenAI budget), so it runs while GenAI is paused too: the inbox simply waits."""
    c = ctx or _ctx()
    watcher = SourceWatcher(c.watch, SafeFetcher, c.clock, current=c.modules.get_source)
    out: dict[str, Any] = {}
    try:
        modules = c.modules.list_all()
    except READ_ERRORS as err:
        # The module list refused for now (throttled, timed out): logged under the sweep's event, counted as an
        # error, and checked again on the next schedule (code review leo-relevance r69 #5, r70 #3). A permanent
        # refusal (access denied, a missing table) fails the invocation so its alarm fires (r70 #1).
        if not transient(err):
            raise
        failure = CheckResult("", "error", 0, 0, f"the modules could not be listed ({error_code(err)})").to_public()
        summary = {"ok": 0, "empty": 0, "error": 1, "new": 0, "listing_error": error_code(err)}
        log.warning(json.dumps({"event": "watch", "module": "", **summary, "errors": [failure]}))
        out[""] = summary  # in the result too, so its totals see the skipped sweep (code review r71 #6)
        return out
    fatal: Exception | None = None
    for module in modules:
        if module.template != "scout" or not module.enabled:
            continue
        try:
            sources = c.modules.list_sources(module.slug)
        except Exception as err:  # a source row that no longer parses too, not only a table error (7d6a3cc1 L2)
            # A permanent refusal fails the invocation so its alarm fires (code review r70 #1), once the other
            # modules are checked: raised at the end, not here, so they are not skipped (r71 #3).
            if not transient(err):
                fatal = fatal or err
            # One module's listing refused (throttled, timed out) is that module's error: the other modules are
            # still checked (code review leo-relevance r67 #2).
            code = error_code(err)
            # Counted as an error and logged under the sweep's own event, so a total of errors sees it (r68 #3).
            out[module.slug] = {"ok": 0, "empty": 0, "error": 1, "new": 0, "listing_error": code}
            failure = CheckResult("", "error", 0, 0, f"the sources could not be listed ({code})").to_public()
            log.warning(json.dumps({"event": "watch", "module": module.slug, **out[module.slug], "errors": [failure]}))
            continue
        try:
            results = watcher.check_all(module.slug, sources)
        except SweepRefused as refused:
            # A permanent refusal in this module: its results are logged and the later modules still checked,
            # then the sweep fails at the end so its alarm fires (code review leo-relevance r73 #1).
            results, fatal = refused.results, fatal or refused.cause
        counts = {s: sum(1 for r in results if r.status == s) for s in ("ok", "empty", "error")}
        out[module.slug] = {**counts, "new": sum(r.new for r in results)}
        log.info(
            json.dumps(
                {
                    "event": "watch",
                    "module": module.slug,
                    **out[module.slug],
                    "errors": [r.to_public() for r in results if r.status != "ok"][:50],
                }
            )
        )
    if fatal is not None:
        raise fatal
    return out


def crawl(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    """Async Lambda: crawl one product's documentation and index the pages."""
    c = ctx or _ctx()
    product = c.products.get(str(event["product_id"]))
    fetcher = SafeFetcher()
    try:
        report = DocsCrawler(fetcher).crawl(list(product.doc_urls))
    finally:
        fetcher.close()
    updated = c.products.store_crawl(product.id, report, product.doc_urls)
    log.info(json.dumps({"event": "crawl", "product": product.id, **report.to_public()}))
    return {"product_id": product.id, "pages": updated.web_pages, "status": updated.web_status.value}


def _time_left(context: Any) -> bool:
    """Whether the seed Lambda has time for another migration page (always, outside Lambda)."""
    remaining = context.get_remaining_time_in_millis() / 1000 if context is not None else float("inf")
    return bool(remaining > SEED_RESERVE_SECONDS)


class InvalidSeedBundleError(ValidationError):
    """The bundle file itself does not parse, told apart from a ValidationError a bundle step raised, which goes
    through the retry rule like any other cause."""


def _apply_bundle(c: Any) -> dict[str, Any] | None:
    """The deployment's seed bundle, if the deploy named one. A bundle that does not parse fails the deploy, after
    the migrations and the import like any bundle error, with its own message; problems with single entries are
    reported in the seed log and the rest is still applied, as with the built-in modules."""
    key = c.settings.seed_bundle_key
    if not key:
        return None
    bucket = c.settings.seed_bundle_bucket or c.settings.assets_bucket
    body = c.s3.get_object(Bucket=bucket, Key=key)["Body"].read()
    try:
        bundle = parse_bundle(json.loads(body))
    except (ValueError, RecursionError) as err:  # json's errors (nesting too deep too) and ValidationError
        details = getattr(err, "details", None) or {}
        problems = "; ".join(str(e) for e in details.get("errors", []))
        message = str(err) if isinstance(err, ValidationError) else f"seed bundle {key} is not JSON"
        # The bad entries in the message itself, which is all the Lambda error shows.
        raise InvalidSeedBundleError(f"{message}: {problems}"[:2000] if problems else message, details) from err

    def rejected(proposal: dict[str, Any]) -> None:
        """The row the API's reject writes, by the seed, as soon as the seed rejects a reader's proposal: a manager
        sees who lost which one, and why, even if the seed fails or is killed later (ported from Leo)."""
        target = f"{proposal['module']}/{proposal['id']}"
        try:
            c.audit.record_actor(
                "system:seed",
                "",
                "source.reject",
                target,
                {k: v for k, v in proposal.items() if k not in ("module", "id")} | {"reason": "seed_bundle"},
            )
        except Exception:
            log.exception(json.dumps({"event": "audit.write_failed", "action": "source.reject", "target": target}))

    result = Seeder(c.ops_table, c.modules, c.profile, on_reject=rejected).apply(bundle).to_public()
    try:
        c.audit.record_actor(
            "system:deploy",
            "",
            "seed.applied",
            key,
            {
                "modules": result["modules"],
                "sources_added": result["sources_added"],
                "sources_skipped": result["sources_skipped"],
                "sources_retired": result["sources_retired"],
                # How many readers' proposals the seed rejected; each has its own source.reject row.
                "proposals_rejected": result["proposals_rejected"],
                "errors": len(result["errors"]),
                "retry": result["retry"],
            },
        )
    except Exception:
        log.exception(json.dumps({"event": "audit.write_failed", "action": "seed.applied", "target": key}))
    return result


def _bundle_error_detail(err: BaseException) -> str:
    """The error and any notes on it (the bundle step that failed before a refused save), in one line."""
    return "; ".join([error_text(err), *getattr(err, "__notes__", ())])


def _not_seeded(failed: Any) -> str:
    """The built-in modules that could not be seeded, as a suffix for an error message ("" when none)."""
    return f"; built-in modules not seeded: {', '.join(sorted(failed))}" if failed else ""


def _passing(err: Exception) -> bool:
    """A throttled or 5xx S3 or DynamoDB call, a network failure or timeout (botocore's, or a graph call's), a
    ConcurrentWriteError (an administrator saved the module first), or a retryable ServiceUnavailableError. Any other
    domain error (a ValidationError for a corrupt migration cursor) fails the next run the same way."""
    if isinstance(err, ConcurrentWriteError):
        return True
    if isinstance(err, DomainError):
        return isinstance(err, ServiceUnavailableError) and err.retryable
    if isinstance(err, (TimeoutError, ConnectionError, CredentialRetrievalError)):
        return True  # CredentialRetrievalError: as graph/cypher.py treats it
    return isinstance(err, READ_ERRORS) and _transient(err)


def _retryable(errors: list[Exception], report: Any) -> bool:
    """Whether running the Seed again can succeed: every cause passes, the built-ins not seeded included. A
    built-in failure with no recorded error counts as passing, as before."""
    return all(_passing(e) for e in [*errors, *getattr(report, "causes", {}).values()])


def _bundle_failure(
    message: str, err: Exception, report: Any, later: Exception | None = None
) -> ServiceUnavailableError:
    """The error a bundle that could not be applied fails the Seed with: retryable when every cause passes,
    SeedBundleError when any lasts, because a retry fails the same way until an operator fixes it."""
    errors = [err] if later is None else [err, later]
    kind = ServiceUnavailableError if _retryable(errors, report) else SeedBundleError
    details: dict[str, Any] = {"error": _bundle_error_detail(err), "failed": sorted(report.failed)}
    if later is not None:
        details["later"] = _bundle_error_detail(later)  # the error after the bundle one, in full
    if isinstance(err, DomainError) and err.details.get("errors"):
        details["errors"] = err.details["errors"]  # an invalid file's bad entries
    return kind(message + _not_seeded(report.failed), details)


def seed(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    c = ctx or _ctx()

    def audited(action: str, slug: str, details: dict[str, Any]) -> None:
        """A deploy created a module or changed what one may do: a security-relevant edit, so it gets
        its own row as soon as it lands. Written inside the seed, not after it: a seed that stopped
        half-way used to leave the grant changes it had already made with no audit trail at all."""
        try:
            c.audit.record_actor("system:deploy", "", action, slug, details)
        except Exception:
            log.exception(json.dumps({"event": "audit.write_failed", "action": action, "target": slug}))

    report = c.modules.seed_builtins("system:deploy", audited)
    if report.failed:
        # The error text for each, in the log only: it can carry role and table ARNs, so for the built-ins the
        # Lambda message and the audit row name the modules alone. The bundle and later
        # errors keep their full text in the message.
        log.error(json.dumps({"event": "seed.builtins_failed", "failed": report.failed}))
    bundle: dict[str, Any] | None = None
    bundle_error: Exception | None = None
    try:
        bundle = _apply_bundle(c)
    except Exception as err:
        # A bundle that cannot be applied (a refused seed-state read or save, an invalid file) fails the deploy,
        # but only at the end: the migrations and the 1.0 graph import below still run, as with a built-in
        # module that could not be seeded.
        bundle_error = err
        # What the bundle wrote before it failed (modules created with their grants, sources added or retired):
        # with no seed.applied row for it, this row and the log line are its only record.
        partial = getattr(err, "seed_result", None)
        landed = partial.to_public() if isinstance(partial, SeedResult) else None
        log.exception(json.dumps({"event": "seed.bundle_failed", "error": type(err).__name__, "applied": landed}))
        # The error code and type only: an AccessDenied message carries role and table ARNs, which the admin
        # audit view would show. The full text is in the log line above.
        details: dict[str, Any] = {"error": _error_code(err)}
        if landed is not None:
            details["applied"] = {k: v for k, v in landed.items() if k != "errors"}
        audited("seed.failed", c.settings.seed_bundle_key, details)
    try:
        # The default writing skills (humanizer, no-ai-slop), and each built-in offered them once. Inside this
        # block, so a failure here is judged and named with the bundle error and the built-ins, and the bundle has
        # already run.
        skills_written = c.skills.seed_defaults()
        skills_offered = c.modules.offer_skills(DEFAULT_SKILLS)
        # Data migrations: idempotent re-keys that run on every deploy, because the previous release can
        # undo them after a rollback (CR3-01, P3-003). One that runs short of time stops with its place
        # recorded and resumes on the next deploy (B3-019). The tombstone split runs first: until it has,
        # a deleted private writer that only the legacy item records would not count as private (SR3-01).
        ledger = MigrationLedger(c.ops_table)

        keep_going = functools.partial(_time_left, context)
        tombstones_split = ledger.run("split_tombstone:v1", c.modules.split_tombstone, keep_going)
        rekeyed = ledger.run(
            "rekey_list_index:v1", lambda start, hook: c.graph.rekey_list_index(start=start, on_page=hook), keep_going
        )
        names_moved, name_collisions = ledger.run(
            "rekey_names:v1", lambda start, hook: c.graph.rekey_names(start=start, on_page=hook), keep_going
        )
        marks_indexed = ledger.run(
            "index_working_marks:v1",
            lambda start, hook: c.insights.index_working_marks(start=start, on_page=hook),
            keep_going,
        )
        listings = ledger.run(
            "index_created:v1", lambda start, hook: c.graph.index_created(start=start, on_page=hook), keep_going
        )
        # An upgrade from 1.0: the graph table the stack retained is read into Neptune, once (see graph.legacy).
        imported = None
        c.graph.release_import_gate(c.settings.legacy_graph_table if c.legacy_import is not None else None)
        if c.legacy_import is not None:
            imported = run_import(c.ops_table, ledger, c.legacy_import, keep_going, c.settings.legacy_graph_table)
    except Exception as later:
        if bundle_error is None:
            if not report.failed:
                raise
            # Named in the message too, which is all the Lambda error shows, or they would only be met one redeploy
            # later.
            # Retryable only when the wrapped error is: a refused call fails the next Seed the same way.
            kind = ServiceUnavailableError if _retryable([later], report) else SeedFailedError
            raise kind(
                f"the Seed failed: {_bundle_error_detail(later)}{_not_seeded(report.failed)}",
                {"error": _bundle_error_detail(later), "failed": sorted(report.failed)},
            ) from later
        # A migration or the import failed after the bundle did: both are named, and the built-ins not seeded,
        # or a cause would only be met one redeploy later.
        raise _bundle_failure(
            f"the seed bundle could not be applied: {_bundle_error_detail(bundle_error)}; then the Seed failed: "
            f"{_bundle_error_detail(later)}",
            bundle_error,
            report,
            later,
        ) from later
    log.info(
        json.dumps(
            {
                "event": "seed",
                "created": report.created,
                "skills_written": skills_written,
                "skills_offered": skills_offered,
                "migrated": report.migrated,
                "failed": sorted(report.failed),
                "rekeyed": rekeyed,
                "names_moved": names_moved,
                "name_collisions": name_collisions,
                "working_marks_indexed": marks_indexed,
                "tombstone_names_split": tombstones_split,
                "listings_indexed": listings,
                "graph_imported": imported,
                "warnings": report.warnings,
                "bundle": bundle,
            }
        )
    )
    if bundle_error is not None:
        if isinstance(bundle_error, InvalidSeedBundleError) and not report.failed:
            raise bundle_error  # an invalid bundle file: its message names the bad entries
        # The Lambda error message is str() of the error, which leaves out exception notes and details: the
        # refused call, the step that failed before it and any built-in modules that could not be seeded are put
        # in the message itself.
        raise _bundle_failure(
            f"the seed bundle could not be applied: {_bundle_error_detail(bundle_error)}", bundle_error, report
        ) from bundle_error
    if report.failed:
        # Every other built-in was still created or repaired, and each change is already audited:
        # the deploy is told at the end instead of stopping at the first module it cannot write.
        # Named in the message as on every other path, and retryable only when each cause passes.
        kind = ServiceUnavailableError if _retryable([], report) else SeedFailedError
        raise kind(
            f"some built-in modules could not be seeded: {', '.join(sorted(report.failed))}",
            {"failed": sorted(report.failed)},
        )
    out = {
        "created": report.created,
        "migrated": sorted(report.migrated),
        "failed": sorted(report.failed),
        "warnings": sorted(report.warnings),
    }
    if bundle is not None and bundle.get("retry"):
        # Some of the bundle was not applied, or its seed state could not be read or saved, for a reason a
        # later run may clear (throttled, a 5xx, a network failure), a profile read or save failed, a module was
        # full, a reader's proposal awaits a decision or a source at its address changed meanwhile
        # (see the Seed log's ``bundle.errors``): it is applied again when the Seed next runs, which the deploy
        # output now says instead of only the log. A refused seed-state read or save fails the deploy instead.
        out["seed_bundle_retry"] = True
    if imported is not None:
        # An import that ran out of time resumes when the Seed runs again: the next deploy that changes it,
        # or `aws lambda invoke` by hand (see Upgrading in the implementation guide).
        out["graph_imported"] = imported
    return out


def digest_schedule(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    c = ctx or _ctx()
    if not c.settings.digest.any:
        return {"queued": 0, "skipped": 0, "failed": 0}
    out: dict[str, Any] = c.delivery_runner.schedule(c.client("sqs"), c.clock.now())
    log.info(json.dumps({"event": "digest.schedule", **out}))
    return out


def digest_send(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    """SQS, batch size 1, partial batch failures: a transient failure (a timeout, a 5xx) is reported back so the
    queue redelivers it; after three receives it goes to the dead-letter queue. A message naming no delivery is
    dropped. A Slack rate limit is no fault of the message, so it does not use up a receive: the send is put back
    on the queue as a new message delayed by Slack's ``Retry-After`` (up to ``MAX_REQUEUES`` times), and only if
    that fails is the message held back that long and reported as a failure."""
    c = ctx or _ctx()
    failures: list[dict[str, str]] = []
    for record in event.get("Records") or []:
        message_id = str(record.get("messageId", ""))
        if not c.settings.digest.any:
            continue
        named = parse_message(str(record.get("body", "")))
        if named is None:
            log.warning(json.dumps({"event": "digest.bad_message", "message": message_id}))
            continue
        claim = named.claim or message_id
        try:
            outcome = c.delivery_runner.deliver(
                named.subject, named.id, due=named.due, token=claim, remaining_ms=_remaining(context)
            )
        except TransientDeliveryError as err:
            log.warning(json.dumps({"event": "digest.retry", "delivery": named.id, "code": err.code}))
            if err.retry_after and _requeue(c, named, claim, err.retry_after):
                continue
            _hold_back(c, record, err.retry_after)
            failures.append({"itemIdentifier": message_id})
            continue
        except Exception:
            log.exception(json.dumps({"event": "digest.send_failed", "delivery": named.id}))
            failures.append({"itemIdentifier": message_id})
            continue
        log.info(json.dumps({"event": "digest.sent", "delivery": named.id, "outcome": outcome}))
    return {"batchItemFailures": failures}


def _remaining(context: Any) -> Callable[[], int] | None:
    """The Lambda context's clock of the run time left, when there is one."""
    clock = getattr(context, "get_remaining_time_in_millis", None)
    return cast(Callable[[], int], clock) if callable(clock) else None


def _requeue(c: Any, named: Queued, claim: str, seconds: int) -> bool:
    """Put a rate-limited send back on the queue as a new message, delayed by ``seconds`` (SQS allows up to 15
    minutes), with its receive count fresh. It keeps the first message's claim on the scheduled time, so the
    duplicate check lets it through. False once it was put back ``MAX_REQUEUES`` times, or when the queue
    refused it: the caller then reports the message as failed, as before."""
    if named.requeues >= MAX_REQUEUES or not c.settings.digest.queue_url:
        return False
    try:
        c.client("sqs").send_message(
            QueueUrl=c.settings.digest.queue_url,
            MessageBody=named.body(claim),
            DelaySeconds=max(1, min(seconds, 900)),
        )
    except Exception:
        log.exception(json.dumps({"event": "digest.requeue_failed", "delivery": named.id}))
        return False
    log.info(json.dumps({"event": "digest.requeued", "delivery": named.id, "requeues": named.requeues + 1}))
    return True


def _hold_back(c: Any, record: dict[str, Any], seconds: int | None) -> None:
    """Make a rate-limited message visible again only after Slack's Retry-After (best effort)."""
    handle = record.get("receiptHandle")
    if not seconds or not handle or not c.settings.digest.queue_url:
        return
    _step(
        c.client("sqs").change_message_visibility,
        "digest.hold_back",
        QueueUrl=c.settings.digest.queue_url,
        ReceiptHandle=handle,
        VisibilityTimeout=max(1, min(seconds, 43_200)),
    )


def digest_feedback(event: dict[str, Any], context: Any, ctx: Any = None) -> dict[str, Any]:
    c = ctx or _ctx()
    if not c.settings.digest.email:
        return {"suppressed": 0, "ignored": len(event.get("Records") or [])}
    out = Feedback(c.deliveries).handle(event)
    log.info(json.dumps({"event": "digest.feedback", **out}))
    return out
