# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The service context's topic-watch services: the matcher, the judge's switches, and a context without topics."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from insights_radar.api.context import AppContext, Settings
from insights_radar.insights.topic_judge import TopicJudge
from insights_radar.insights.topics import TopicMatcher, topic_watches

BASE = {
    "AIR_NEPTUNE_ENDPOINT": "db.example",
    "AIR_SEARCH_ENDPOINT": "https://abc.us-east-1.aoss.amazonaws.com",
    "AIR_OPS_TABLE": "o",
    "AIR_ASSETS_BUCKET": "b",
    "AIR_KB_ID": "KB",
    "AIR_RUN_KEY_ID": "k",
}
JUDGE = {"AIR_TOPIC_JUDGE_BUDGET": "200000", "AIR_GUARDRAIL_ID": "g1", "AIR_GUARDRAIL_VERSION": "3"}


class _Session:
    def client(self, name: str, **_: Any) -> Any:
        return MagicMock(name=name)

    def resource(self, name: str, **_: Any) -> Any:
        return SimpleNamespace(Table=lambda table: MagicMock(table_name=table))


def _ctx(env: dict[str, str], *, scoped: bool = False) -> AppContext:
    return AppContext(Settings.from_env(env), session=_Session(), request_scoped=scoped)


def test_the_context_builds_the_topic_matcher() -> None:
    assert isinstance(_ctx(BASE).topic_matcher, TopicMatcher)


def test_the_judge_is_built_when_it_has_a_budget_and_a_guardrail() -> None:
    assert isinstance(_ctx({**BASE, **JUDGE}).topic_judge, TopicJudge)


@pytest.mark.parametrize(
    ("env", "scoped"),
    [
        ({**BASE, **JUDGE}, True),  # the API never waits on the judge
        ({**BASE, **JUDGE, "AIR_TOPIC_JUDGE_BUDGET": "0"}, False),
        ({**BASE, "AIR_TOPIC_JUDGE_BUDGET": "200000", "AIR_GUARDRAIL_ID": "g1"}, False),
        ({**BASE, "AIR_TOPIC_JUDGE_BUDGET": "200000"}, False),
    ],
)
def test_the_judge_is_off_in_the_api_or_without_a_budget_or_guardrail(env: dict[str, str], scoped: bool) -> None:
    assert _ctx(env, scoped=scoped).topic_judge is None


def test_a_context_without_topic_watches_has_no_topics_callback() -> None:
    assert topic_watches(SimpleNamespace()) is None
