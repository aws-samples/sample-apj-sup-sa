# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A cancelled run's runtime reports the entities it left unused (``run_cleanup``): Cancel stops the run's
execution, so the finalize step that carries that list for every other ending never runs (airup probe
2026-12-11)."""

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.core.tokens import TokenUsage
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.modules.repository import RunStatus
from tests.integration.harness import Client, TestContext


@pytest.fixture
def ctx(cypher: Any, ops_table: Any, clock: FixedClock) -> TestContext:
    return TestContext(cypher, ops_table, clock)


@pytest.fixture
def api(ctx: TestContext) -> Client:
    from insights_radar.api.app import Application

    return Client(Application(ctx))


def _entity(ctx: TestContext, title: str, actor: str = "module:scout") -> Node:
    node, created = ctx.graph.upsert_entity(Node(id="", type=NodeType.ORGANIZATION, title=title), actor)
    assert created
    return node


def _started(ctx: TestContext) -> tuple[Any, str]:
    run = ctx.module_service.start("scout", "manual", "user:u")
    return run, ctx.tokens.issue("scout", run.run_id, ctx.modules.get("scout").tools, 600)


def test_a_cancelled_runs_runtime_removes_what_it_left_unused(api: Client, ctx: TestContext) -> None:
    run, token = _started(ctx)
    unused = _entity(ctx, "Left unused")
    other = _entity(ctx, "Another module's", actor="module:signal")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    assert ctx.graph.get(unused.id).id == unused.id  # Cancel itself removes nothing: it cannot know what is used
    status, body = api.tool("run_cleanup", token, {"created_entities": [unused.id, other.id, "fact/x", 7]})
    assert status == 200 and body["result"]["removed"] == [unused.id]
    assert not ctx.graph.get_many([unused.id]) and ctx.graph.get(other.id).id == other.id
    status, body = api.tool("run_cleanup", token, {"created_entities": [unused.id]})  # asked again: nothing left
    assert status == 200 and body["result"]["removed"] == []


@pytest.mark.parametrize("ending", [None, RunStatus.SUCCEEDED, RunStatus.BUDGET_EXHAUSTED, RunStatus.FAILED])
def test_only_a_cancelled_run_is_cleaned_this_way(api: Client, ctx: TestContext, ending: RunStatus | None) -> None:
    """A live run is not finished; one that succeeded keeps what it made (r54); any other ending had its list
    through finalize."""
    run, token = _started(ctx)
    unused = _entity(ctx, "Kept")
    if ending is not None:
        ctx.module_service.finalize("scout", run.run_id, ending, TokenUsage())
    status, body = api.tool("run_cleanup", token, {"created_entities": [unused.id]})
    assert status == 200 and body["result"]["removed"] == []
    assert ctx.graph.get(unused.id).id == unused.id


def test_an_entity_made_after_the_cancel_is_not_the_runs(api: Client, ctx: TestContext, clock: FixedClock) -> None:
    from datetime import timedelta

    run, token = _started(ctx)
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    clock.advance(timedelta(seconds=3))  # past RUN_END_GRACE: a later run of the module wrote it
    later = _entity(ctx, "A later run's")
    status, body = api.tool("run_cleanup", token, {"created_entities": [later.id]})
    assert status == 200 and body["result"]["removed"] == []


def test_run_cleanup_takes_only_its_list(api: Client, ctx: TestContext) -> None:
    run, token = _started(ctx)
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    status, _ = api.tool("run_cleanup", token, {"created_entities": [], "extra": 1})
    assert status == 400
    status, body = api.tool("run_cleanup", token, {"created_entities": "x"})
    assert status == 200 and body["result"]["removed"] == []


def test_a_failed_cleanup_is_logged_and_removes_nothing(ctx: TestContext, caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        def remove(self, *a: Any, **kw: Any) -> list[str]:
            raise RuntimeError("graph down")

    run, _ = _started(ctx)
    unused = _entity(ctx, "Kept")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    ctx.module_service._orphans = Broken()
    assert ctx.module_service.clean_cancelled("scout", run.run_id, [unused.id]) == []
    assert "cancelled run" in caplog.text
    ctx.module_service._orphans = None
    assert ctx.module_service.clean_cancelled("scout", run.run_id, [unused.id]) == []
    assert ctx.module_service.clean_cancelled("scout", "no-such-run", [unused.id]) == []  # round 4 #3


@pytest.mark.parametrize(
    ("offset", "status", "finished", "kept"),
    [
        (5, RunStatus.RUNNING, None, True),  # started after it, while its runtime had not reported yet
        (5, RunStatus.SUCCEEDED, 9, True),  # started after it and may have taken an entity up by name
        (-60, RunStatus.RUNNING, None, True),  # ran alongside it
        (-60, RunStatus.SUCCEEDED, 5, True),  # finished after it started
        (-60, RunStatus.SUCCEEDED, -30, False),  # over before it started: no overlap
        (-9 * 3600, RunStatus.RUNNING, None, False),  # older than any run can live: not looked at
    ],
)
def test_a_cancelled_run_overlapped_by_another_keeps_its_entities(
    api: Client, ctx: TestContext, offset: int, status: RunStatus, finished: int | None, kept: bool
) -> None:
    """Security review of the cancel fix #1: Cancel frees the slot before the runtime reports."""
    from dataclasses import replace
    from datetime import timedelta

    from insights_radar.core.clock import iso, parse_iso

    run, token = _started(ctx)
    unused = _entity(ctx, "Whose is it")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    start = parse_iso(run.started_at)
    at = lambda s: iso(start + timedelta(seconds=s))  # noqa: E731
    other = replace(
        run,
        run_id=ctx.modules.new_run_id(),
        started_at=at(offset),
        status=status,
        finished_at=at(finished) if finished is not None else None,
    )
    ctx.modules.put_run(other)
    status_code, body = api.tool("run_cleanup", token, {"created_entities": [unused.id]})
    assert status_code == 200 and bool(body["result"]["removed"]) is not kept


def test_the_overlap_check_reads_every_page_of_runs(ctx: TestContext) -> None:
    from dataclasses import replace

    run, _ = _started(ctx)
    live = replace(run, run_id="other", status=RunStatus.RUNNING)
    pages = {None: ([run], "2"), "2": ([live], None)}
    ctx.module_service._repo.list_runs = lambda slug, limit, cursor: pages[cursor]  # type: ignore[method-assign]
    assert ctx.module_service._overlapping_run(run)
    pages[None] = ([run], None)
    assert not ctx.module_service._overlapping_run(run)


def test_a_run_that_succeeded_before_the_cancel_keeps_what_it_made(api: Client, ctx: TestContext) -> None:
    """Code review r54, and of this fix round 2 #1: the Cancel landed after the run's last turn."""
    run, token = _started(ctx)
    made = _entity(ctx, "Made on purpose")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    status, body = api.tool("run_cleanup", token, {"created_entities": [made.id], "status": "succeeded"})
    assert status == 200 and body["result"]["removed"] == []
    assert ctx.graph.get(made.id).id == made.id
    status, body = api.tool("run_cleanup", token, {"created_entities": [made.id], "status": "cancelled"})
    assert status == 200 and body["result"]["removed"] == [made.id]


def test_a_run_that_never_started_does_not_block_the_cleanup(api: Client, ctx: TestContext, clock: FixedClock) -> None:
    """Code review of the cancel fix, round 3 #3 and round 4 #1: it wrote nothing, whichever step refused it."""
    from dataclasses import replace

    from insights_radar.modules.service import NOT_STARTED

    run, token = _started(ctx)
    unused = _entity(ctx, "Left unused")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    for ending, error in ((RunStatus.FAILED, f"{NOT_STARTED}: ClientError"), (RunStatus.CANCELLED, "not started: X")):
        ctx.modules.put_run(replace(run, run_id=ctx.modules.new_run_id(), status=ending, error=error))
    status, body = api.tool("run_cleanup", token, {"created_entities": [unused.id]})
    assert status == 200 and body["result"]["removed"] == [unused.id]
    page = ctx.audit.page(clock.now().strftime("%Y-%m-%d"), 100)[0]
    rows = [r for r in page if r["action"] == "graph.delete_run_orphans"]
    assert [r["details"]["removed"][0]["id"] for r in rows] == [unused.id]  # audited as it happened (round 4 #2)
    assert "kept" not in rows[0]["details"]  # a per-delete row has no run total (round 5 #3)


def test_a_run_cancelled_while_queued_does_not_block_the_cleanup(api: Client, ctx: TestContext) -> None:
    """Code review of the cancel fix, round 5 #1: it never had an execution, so it wrote nothing."""
    from dataclasses import replace

    run, token = _started(ctx)
    unused = _entity(ctx, "Left unused")
    ctx.module_service.cancel("scout", run.run_id, "user:u")
    queued = replace(run, run_id=ctx.modules.new_run_id(), status=RunStatus.CANCELLED, execution_arn=None, error=None)
    ctx.modules.put_run(queued)
    status, body = api.tool("run_cleanup", token, {"created_entities": [unused.id]})
    assert status == 200 and body["result"]["removed"] == [unused.id]


def test_the_cleanup_stops_at_its_deadline(ctx: TestContext, caplog: pytest.LogCaptureFixture) -> None:
    """Code review of the cancel fix, round 3 #1: the AgentTools function has 29 s."""
    from insights_radar.graph.moderation import RunOrphans

    run, _ = _started(ctx)
    unused = _entity(ctx, "Left unused")
    done = ctx.module_service.cancel("scout", run.run_id, "user:u")
    orphans = RunOrphans.of(ctx)
    removed = orphans.remove("scout", "module:scout", run.run_id, done.started_at, [unused.id], deadline=0.0)
    assert removed == [] and ctx.graph.get(unused.id).id == unused.id
    assert "ran out of time" in caplog.text
