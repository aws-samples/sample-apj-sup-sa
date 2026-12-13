# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Time source. Injected everywhere so tests can freeze it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """A clock tests can move by hand."""

    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock needs a timezone-aware datetime")
        self._at = at

    def now(self) -> datetime:
        return self._at

    def advance(self, delta: timedelta) -> None:
        self._at = self._at + delta


def iso(dt: datetime) -> str:
    """RFC 3339 UTC with millisecond precision, e.g. ``2026-10-02T08:14:00.000Z``."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(value: str) -> datetime:
    """Parse an RFC 3339 timestamp into an aware UTC datetime. A time with no UTC value (the first or last hours of
    the calendar, "0001-01-01T00:00:00+01:00") is a ValueError like any other bad timestamp, so a caller's
    validation answers it rather than a 500 (code review leo-relevance r94 #1)."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp has no timezone: {value!r}")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as err:
        raise ValueError(f"timestamp has no UTC time: {value!r}") from err
