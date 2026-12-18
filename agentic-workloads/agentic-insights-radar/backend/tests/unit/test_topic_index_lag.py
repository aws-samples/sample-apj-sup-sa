# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The digest's topic window runs TOPIC_INDEX_LAG behind the lists' window (code review 4ff7d95d #3)."""

from insights_radar.insights.digest import TOPIC_INDEX_LAG, _lagged


def test_a_time_moves_back_by_the_index_lag() -> None:
    assert TOPIC_INDEX_LAG.total_seconds() == 300
    assert _lagged("2026-12-17T10:05:00+00:00").startswith("2026-12-17T10:00:00")


def test_text_that_is_not_a_time_is_kept() -> None:
    assert _lagged("") == ""
    assert _lagged("not a time") == "not a time"
