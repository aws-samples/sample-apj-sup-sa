# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The row a failed audit put returns (code review leo-relevance r54 #4): read only when it is a real row."""

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.audit.log import _held_row


@pytest.mark.parametrize("raw", [None, {}, [], "row"])
def test_no_row_returned_is_none(raw: Any) -> None:
    assert _held_row(raw) is None


def test_a_row_is_read_in_plain_values() -> None:
    assert _held_row({"actor": {"S": "a"}, "n": {"N": "2"}}) == {"actor": "a", "n": 2}


def test_a_row_that_cannot_be_read_is_none() -> None:
    # A typed value the deserializer does not know: never taken for this call's own row.
    assert _held_row({"actor": {"XX": "a"}}) is None
