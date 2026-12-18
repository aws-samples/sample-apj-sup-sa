# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The sender hands its time before the send reserve to the topic judge (code review b0a3d890 #1, #3)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from insights_radar.insights.delivery_runner import SEND_RESERVE_MS, DeliveryRunner
from insights_radar.insights.topics import JUDGE_CALL_SECONDS


def _section(remaining_ms: Any) -> Any:
    seen: dict[str, Any] = {}

    def topics(subject: str, **kw: Any) -> str:
        seen.update(kw, subject=subject)
        return "section"

    runner = SimpleNamespace(_topics=topics)
    audience = SimpleNamespace(watches=True, hidden=lambda n: False)
    got = DeliveryRunner._topic_section(
        cast(Any, runner),
        cast(Any, SimpleNamespace(subject="u-1")),
        cast(Any, audience),
        frozenset(),
        frozenset(),
        remaining_ms,
    )
    assert got == "section" and seen["subject"] == "u-1"
    return seen["remaining"]


def test_the_judge_is_given_the_time_left_before_the_send_reserve_in_seconds() -> None:
    remaining = _section(lambda: SEND_RESERVE_MS + 80_000)
    assert remaining() == 80.0


def test_a_judge_call_that_would_run_into_the_send_reserve_is_not_started() -> None:
    # Just above and just below one judge call's worst case before the reserve: the boundary topic_section checks.
    above = _section(lambda: SEND_RESERVE_MS + (JUDGE_CALL_SECONDS + 1) * 1000)
    below = _section(lambda: SEND_RESERVE_MS + (JUDGE_CALL_SECONDS - 1) * 1000)
    assert above() > JUDGE_CALL_SECONDS >= below()


def test_a_test_send_has_no_run_deadline() -> None:
    assert _section(None) is None


def test_a_channel_post_carries_no_topics() -> None:
    runner = SimpleNamespace(_topics=lambda subject, **kw: "section")
    audience = SimpleNamespace(watches=False, hidden=lambda n: False)
    assert (
        DeliveryRunner._topic_section(
            cast(Any, runner), cast(Any, SimpleNamespace(subject="u-1")), cast(Any, audience), frozenset(), frozenset()
        )
        is None
    )
