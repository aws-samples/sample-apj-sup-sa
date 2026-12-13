# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The source watcher: which items on a module's sources are new, found without a model.

A Scout used to fetch and read every source's listing on every run, so its cost grew with the number of sources
whether or not anything had changed (24 sources took about 1.4 million weighted tokens a run). The watcher fetches
each enabled source on a schedule, lists the items on it (feed entries, a JSON API's records, a page's links) and
keeps a checkpoint of what it has seen. Items it has not seen before wait in the source's inbox; the Scout then
works only on sources with something waiting, and only on those items.

* **Checkpoint.** Per source: the fingerprints of the items seen (the newest ``SEEN_MAX``), when it was checked,
  and the outcome (ok, an error, or a page with no items), so an unreadable source is visible rather than silent.
* **First check.** Everything on the page is the baseline: only items dated within ``FIRST_WINDOW`` of the check
  go to the inbox, so a new source starts at today instead of its whole archive.
* **Inbox.** At most ``PENDING_MAX`` items per source, in the order they were found; the first found are dropped
  first and counted, so an item a feed back-fills later stays behind newer items found before it (r91 #3). Within
  one check, new items join oldest first by their dates, in the direction the whole page's dates show; a page
  whose dates show no direction (none at all, as on every web page, or one date throughout) keeps its own order,
  so one that lists its newest first and brings more than ``PENDING_MAX`` at once loses its newest. A JSON listing
  over ``MAX_ITEMS`` that runs oldest first keeps the last of its first ``JSON_SCAN`` records (an API listing more
  than that oldest first shows no new items); a feed or web page keeps its first. The Scout
  acknowledges the items it recorded or skipped (``source_inbox_ack``); an item it leaves out is shown again on
  the next run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.robotparser
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from itertools import islice, pairwise
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from botocore.exceptions import (
    ChecksumError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    IncompleteReadError,
    ReadTimeoutError,
)

from insights_radar.core.clock import Clock, SystemClock, iso, parse_iso
from insights_radar.core.dynamo import _from_ddb, _to_ddb
from insights_radar.core.errors import ConflictError, NotFoundError
from insights_radar.core.fetch import _STRAY_LT, FEED_PARSE_CHARS, ROBOTS_AGENT, _FeedExtractor
from insights_radar.modules.model import Source
from insights_radar.profile.repository import READ_ERRORS

log = logging.getLogger(__name__)


# Refusals worth another try after a short wait: throttling, a busy or failing service. Any other table error
# (access denied, a missing table, a bad request) fails the same way again (code review leo-relevance r67 #3).
_TRANSIENT_CODES = frozenset(
    {
        "InternalServerError",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "ThrottlingException",
        "TransactionConflictException",
    }
)


def _landed(stored: WatchState, written: WatchState) -> bool:
    """``stored`` is the write of ``written`` (read at its version): the next version, stamped by the same check."""
    return (
        stored.version == written.version + 1
        and stored.checked_at == written.checked_at
        and stored.address == written.address
        and stored.seen == written.seen[-SEEN_MAX:]
    )


# Set on a permanent refusal _take_out has already logged and raised, so _check does not clean up again.
_CLEANUP_REFUSED = "_air_watch_cleanup_refused"


def transient(err: Exception) -> bool:
    """A refusal another try may pass: throttling or a busy service, or a read cut short. An endpoint that cannot
    be reached (DNS, network path) fails the same way again, so it is not one (code review leo-relevance r71 #2)."""
    if isinstance(err, ClientError):
        # Any 5xx reply is the service failing for now, whatever its code (code review 7d6a3cc1 M1).
        status = err.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
        return error_code(err) in _TRANSIENT_CODES or int(status) >= 500
    # A connect timeout or a bad checksum passes on another try as a rule; an endpoint that does not resolve does
    # not (code review r72 #3).
    return isinstance(
        err, (ReadTimeoutError, ConnectTimeoutError, ConnectionClosedError, IncompleteReadError, ChecksumError)
    )


def error_code(err: Exception) -> str:
    """The table's error code, or the class name of a network error, which has no response."""
    if isinstance(err, ClientError):
        return str(err.response.get("Error", {}).get("Code", "error"))
    return type(err).__name__


SEEN_MAX = 3000
PENDING_MAX = 100
MAX_ITEMS = 400  # items read from one page: a site map of thousands is not a listing
FP_VERSION = 2  # checkpoints whose seen list knows title-qualified and bare fingerprints alike (r93 #2)
JSON_SCAN = 4 * MAX_ITEMS  # records a JSON listing is read for, so an oldest-first API's newest can be kept
FIRST_WINDOW = timedelta(hours=24)
# An unseen item dated longer ago than this is an archive page coming into view, not news: seen, not queued.
STALE = timedelta(days=14)
TITLE_MAX = 300
# Bytes, as the table's 400 KB item limit counts (code review leo-relevance r74 #1): PENDING_MAX items of a 1 KB link,
# a TITLE_MAX title (at most 4 bytes a character) and a DATE_MAX date, with SEEN_MAX fingerprints, stay under it.
URL_MAX = 1024
DATE_MAX = 64
MIN_ANCHOR_TEXT = 8
# A listing that shows its notices as text rows without links (Taiwan's law database, Thai DFT): each line this
# long is an item too, fingerprinted with its digit runs masked so a view counter ("viewed 845 times") or a clock
# on the page is not news on every check.
MIN_LINE = 30
_DIGITS = re.compile(r"\d+")
_URLS = re.compile(r"https?://\S+")
CHECK_DEADLINE_SECONDS = 20.0
_TRACKING = re.compile(r"^(utm_[a-z]+|fbclid|gclid|mc_[a-z]+|_ga|ref|source)$", re.IGNORECASE)
_SKIP_SCHEMES = ("javascript:", "mailto:", "tel:", "data:", "#")
_URL_KEYS = ("html_url", "url", "link", "href", "permalink", "web_url")
_ID_KEYS = ("document_number", "id", "guid", "uid", "slug")
_TITLE_KEYS = ("title", "name", "headline", "subject")
_DATE_KEYS = ("publication_date", "published_at", "published", "pubdate", "makingdate", "date", "updated", "created")


@dataclass(frozen=True, slots=True)
class Item:
    """One thing listed on a source: its fingerprint, address (when it has one), title and date as stated."""

    fp: str
    url: str
    title: str
    date: str = ""
    base: str = ""  # the bare fingerprint of an item told apart by its title (_distinct), else ""

    def __post_init__(self) -> None:
        # A lone surrogate (a JSON "\\ud800" escape) cannot be encoded or stored: replaced in the text, so one page
        # can neither raise in the byte cap nor make the table reject the write (code review leo-relevance r75 #1,
        # #3). Never in the link: a replaced character makes another address, so capped() leaves it out (r76 #4).
        for name in ("title", "date"):
            object.__setattr__(self, name, _storable(getattr(self, name)))

    def to_pending(self, found_at: str) -> dict[str, Any]:
        return capped({"fp": self.fp, "url": self.url, "title": self.title, "date": self.date, "found_at": found_at})


def _storable(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def capped(entry: dict[str, Any]) -> dict[str, Any]:
    """A pending entry within the caps: one this build writes, and one an earlier build stored, carried forward
    (code review leo-relevance r75 #2). A link over URL_MAX bytes is left out, never cut (a cut link is a broken
    one), and so is one that cannot be stored as it is (a lone surrogate, r76 #4): url_dropped then tells the Scout
    to find the item on the source's listing (r74 #2, r75 #5, r76 #5). Title and date are text, cut."""
    url = entry.get("url")
    dropped = isinstance(url, str) and (_storable(url) != url or len(url.encode("utf-8")) > URL_MAX)
    out = {k: _storable(v) if isinstance(v, str) else v for k, v in entry.items()}
    if dropped:
        out["url"], out["url_dropped"] = "", True
    for key, cap in (("title", TITLE_MAX), ("date", DATE_MAX)):  # only the keys the entry has
        if isinstance(out.get(key), str):
            out[key] = out[key][:cap]
    return out


class PutRejected(Exception):
    """The table rejected a checkpoint write for what it holds (ValidationException): this source's own error,
    never the sweep's, and the only ValidationException that is (code review leo-relevance r76 #2)."""

    def __init__(self, cause: ClientError) -> None:
        super().__init__(error_code(cause))
        self.cause = cause


_CONTENT_REJECTED = re.compile(r"item size", re.IGNORECASE)  # DynamoDB's own wording, the only one known (r78 #6)


def _content_rejected(err: ClientError) -> bool:
    """A put the table rejected for what it holds (over the item size; stored text is made storable before),
    told by its message from any other ValidationException (a malformed condition or key from a code change),
    which fails the sweep so its alarm fires (code review leo-relevance r77 #2)."""
    message = str(err.response.get("Error", {}).get("Message", ""))
    return error_code(err) == "ValidationException" and bool(_CONTENT_REJECTED.search(message))


class SweepRefused(Exception):
    """A permanent table refusal in one module's check, raised once every source of it is checked: the results
    the caller logs before it fails the sweep, and the refusal it raises (code review leo-relevance r73 #1)."""

    def __init__(self, results: list[CheckResult], cause: Exception) -> None:
        super().__init__(error_code(cause))
        self.results = results
        self.cause = cause


def normalise(url: str) -> str:
    """An address as the checkpoint compares it: lower-case scheme and host, no fragment, no tracking parameters
    (``utm_*``, ``fbclid``...), no trailing slash, the remaining query sorted."""
    parts = urlsplit(url.strip())
    # A lone surrogate is percent-encoded as its own bytes, never replaced: a replaced one ('?') would split the
    # path and make two links one (code review leo-relevance r76 #3, r77 #3). A query escape that is no UTF-8 (Big5,
    # Shift_JIS) is decoded as U+FFFD, as every stored fingerprint was made: two such values of one length then
    # match, a known limit kept so a deploy re-queues nothing (r78 #3, r79 #2). In a feed or JSON listing _distinct
    # parts them by title; on a web page the first link with an address is kept (r80 #2).
    query = urlencode(
        sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING.match(k)),
        errors="surrogatepass",
    )
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:20]  # never raises (r75 #1)


# A date alone with a zone, extended or basic: "2026-10-26+08:00", "2026-10-26+0800", "2026-10-26+08", "20261026Z".
_DATE_ZONED = re.compile(r"(\d{4})(-?)(\d{2})\2(\d{2})(?:([Zz])|([+-]\d{2})(?::?(\d{2}))?)")
# An ISO 8601 date (extended, basic or week) alone, or split from its time by T, t or a space. fromisoformat takes any
# character there, so "2026-10-26+08" would be read as the time 08:00 (code review r95 #1, r96 #2, #4).
# Groups: 1 an extended date (2 its week day), 3 a basic one (4 its week day), 5 the separator, if any.
_ISO_DATE = re.compile(r"(?:(\d{4}-\d{2}-\d{2}|\d{4}-W\d{2}(-\d)?)|(\d{8}|\d{4}W\d{2}(\d)?))([Tt ]|$)")
# RFC 2822 (RSS pubDate), read here rather than by email.utils, which takes any order and any trailing token and
# misreads what it does not know ("+08" as 8 minutes, "CEST" dropped, "0026" as 2026): [day name,] day month year
# time [zone], case-insensitive and ASCII only. The day name is one of the seven; the time takes : or . between its
# parts; the zone is +HHMM with minutes 00-59 and at most 14 hours, also after GMT, UT or UTC (an extra RFC 2822 does
# not define, kept since feeds write it), or UT, UTC (another extra), GMT, Z and the US zone names RFC 2822 lists.
# Anything else is no date (code review r96-r100).
_RFC2822 = re.compile(
    r"(?:(?:mon|tue|wed|thu|fri|sat|sun)\s*,\s*|(?:mon|tue|wed|thu|fri|sat|sun)\s+)?"
    r"(\d{1,2})\s+([a-z]+)\s+(\d{4}|\d{2})\s+(\d{1,2})[:.](\d{2})(?:[:.](\d{2}))?"
    r"\s*(?:(?:gmt|utc?)?([+-]\d{2})([0-5]\d)|(utc?|gmt|z|[ecmp][sd]t))?",
    re.IGNORECASE | re.ASCII,
)
_MONTHS = {
    name: n
    for n, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may", "may"),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}
_ZONE_HOURS = {
    "UT": 0,
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
}

# An ISO time after its date's T, t or space, by our own grammar since fromisoformat reads differently across
# Python versions (3.12 takes a fraction of an hour or minute as seconds, 3.14 takes 24:00 as the next midnight).
# One style per value, as ISO 8601 asks: after an extended date hh, hh:mm or hh:mm:ss and a zone Z, +HH or +HH:MM;
# after a basic one hh, hhmm or hhmmss and Z, +HH or +HHMM; after a space (RFC 3339) only hh:mm or hh:mm:ss of an
# extended date. Hours 00-23, a fraction with digits only after the seconds, the zone straight after the time;
# anything else is no date (code review r102 #1, r103 #1-#2, r104 #1-#2, r105 #2, #4).
_ISO_FRACTION = r"(?:[0-5]\d|60)(?:[.,]\d+)?"
_ISO_TIME = re.compile(
    rf"(?:[01]\d|2[0-3])(?::[0-5]\d(?::{_ISO_FRACTION})?)?(?:[Zz]|[+-](\d{{2}})(?::(\d{{2}}))?)?", re.ASCII
)
_ISO_TIME_BASIC = re.compile(
    rf"(?:[01]\d|2[0-3])(?:[0-5]\d(?:{_ISO_FRACTION})?)?(?:[Zz]|[+-](\d{{2}})(\d{{2}})?)?", re.ASCII
)
_ISO_TIME_SPACED = re.compile(
    rf"(?:[01]\d|2[0-3]):[0-5]\d(?::{_ISO_FRACTION})?(?:[Zz]|[+-](\d{{2}})(?::(\d{{2}}))?)?", re.ASCII
)
# A leap second (:60) in an ISO time, extended or basic, before its fraction and zone: read as :59, as RFC 2822's
# is, since fromisoformat refuses it (code review r102 #3).
_ISO_LEAP = re.compile(r"(?:(?<=[Tt ]\d{2}:\d{2}:)|(?<=[Tt ]\d{4}))60(?=(?:[.,]\d+)?(?:[Zz+-]|$))")


def _zone_ok(hours: str, minutes: str | None) -> bool:
    """A zone offset real zones use: minutes 00-59 and at most 14 hours from UTC (code review r100 #1, r101 #2)."""
    mins = int(minutes or 0)
    return mins <= 59 and int(hours) * 60 + mins <= 14 * 60


def _rfc2822(text: str) -> datetime | None:
    """An RFC 2822 date by ``_RFC2822``, in UTC, or None. A four-digit year written before 1000 is no date ("0026"); a
    two-digit one is read as email.utils does (under 69: 20xx; else 19xx); no zone means UTC, as -0000 does."""
    m = _RFC2822.fullmatch(text)
    if not m or m[2].lower() not in _MONTHS:
        return None
    year = int(m[3])
    if len(m[3]) == 2:
        year += 2000 if year < 69 else 1900
    elif year < 1000:
        return None
    try:
        second = int(m[6] or 0)
        if second == 60:  # a leap second is the last second of its minute (r100 #4); 61-99 stay undated (r101 #1)
            second = 59
        local = datetime(year, _MONTHS[m[2].lower()], int(m[1]), int(m[4]), int(m[5]), second, tzinfo=UTC)
        if m[7]:
            sign = -1 if m[7][0] == "-" else 1
            offset = timedelta(hours=int(m[7][1:]), minutes=int(m[8])) * sign
            if not _zone_ok(m[7][1:], m[8]):  # no zone is further from UTC: a misread, not a date (r100 #1)
                return None
        else:
            offset = timedelta(hours=_ZONE_HOURS[(m[9] or "UT").upper()])
        return local - offset
    except (ValueError, OverflowError):
        return None


def _iso_time_ok(iso: re.Match[str], text: str) -> bool:
    """Whether the time after an ISO date (``_ISO_DATE`` match ``iso``, with a separator) is one ``parse_date``
    reads: in the date's style, after a space only an extended hh:mm[:ss], and never after a week without its day
    (code review r105 #2-#4)."""
    date = iso[1] or iso[3]
    if "W" in date and not (iso[2] or iso[4]):
        return False
    if iso[5] == " " and not iso[1]:
        return False
    grammar = (_ISO_TIME_SPACED if iso[5] == " " else _ISO_TIME) if iso[1] else _ISO_TIME_BASIC
    time = grammar.fullmatch(text, iso.end())
    return time is not None and not (time[1] and not _zone_ok(time[1], time[2]))


def parse_date(value: Any) -> datetime | None:
    """A date as feeds and APIs state it, or None. The forms read, in order:

    * ISO 8601 / RFC 3339 with a zone (``parse_iso``), the date extended, basic or a week date, split from its time
      by T, t or a space;
    * a date alone with a zone, extended or basic, in any of the forms Z, z, +HH:MM, +HHMM, +HH: its midnight there;
    * the same ISO dates without a zone, taken as UTC;
    * RFC 2822 (RSS ``pubDate``) by its own grammar (``_RFC2822``): day month year time zone, in that order.

    Any Unicode space counts as a space, and a leap second (:60) as :59. A time with no UTC value (the first or last
    hours of the calendar), an RFC 2822 four-digit year written before 1000 (ISO years from 0001 are read), a zone
    offset with minutes over 59 or more than 14 hours (in every form), an ISO time outside ``_iso_time_ok`` (hour
    24, a fraction of an hour or minute, a fraction mark without digits, a zone with seconds or a space before it,
    extended and basic forms mixed, a basic or hour-only time after a space, a time after a week with no day), and
    any other form (another order, asctime, a comment, AM/PM, a zone outside ``_RFC2822``) are undated, the same on
    every Python version (code review r93 #1, r94 #2, #3, r95 #1, #2, r96 #1-#5, r97 #1-#3, r98 #1-#3, #5, r99
    #1-#6, r100 #1-#7, r101 #1-#4, r102 #1-#4, r103 #1-#3, r104 #1-#2, r105 #2-#5)."""
    if not isinstance(value, str) or not value.strip():
        return None
    # Every Unicode space (&nbsp;, &thinsp;, &#8239; in a feed) is a space (code review r101 #3, r102 #4).
    text = re.sub(r"\s", " ", value.strip())
    iso = _ISO_DATE.match(text)
    iso_shaped = iso is not None
    if iso:
        if iso[5] and not _iso_time_ok(iso, text):
            return None
        text = _ISO_LEAP.sub("59", text)
        try:
            return parse_iso(text)
        except ValueError:
            pass
    zoned = _DATE_ZONED.fullmatch(text)
    if zoned:
        if zoned[6] and not _zone_ok(zoned[6][1:], zoned[7]):
            return None
        zone = "+00:00" if zoned[5] else f"{zoned[6]}:{zoned[7] or '00'}"
        try:
            return parse_iso(f"{zoned[1]}-{zoned[3]}-{zoned[4]}T00:00:00{zone}")
        except ValueError:
            return None
    if iso_shaped:
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        # One with a zone that parse_iso refused has no UTC time: undated, never shifted by dropping its zone.
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else None
    return _rfc2822(text)


def direction(dates: Iterable[datetime | None]) -> int:
    """A listing's direction from the dates of its items in listing order: 1 when more of its dated items step back
    in time than forward (newest first), -1 when more step forward (oldest first), 0 when they show none (no dates,
    one date throughout, or as many each way). The one rule for ordering and capping (code review r93 #5)."""
    known = [d for d in dates if d is not None]
    back = sum(1 for a, b in pairwise(known) if b < a)
    forward = sum(1 for a, b in pairwise(known) if b > a)
    return (back > forward) - (forward > back)


def newest_first(dates: Iterable[datetime | None]) -> bool:
    """Whether a listing puts its newest first (``direction`` 1)."""
    return direction(dates) > 0


def oldest_first(items: list[tuple[Item, datetime | None]], reverse: bool | None = None) -> list[Item]:
    """A check's new items, oldest first, so the inbox's tail is the newest (r88 #2, #6, r89 #1, r90 #1, #2).

    ``reverse`` says the listing puts its newest first, judged from every item on the page, the ones seen before
    too (r91 #1, #2); without it, from these items' own dates. A newest-first listing is reversed, which also puts
    items of the same date newest last. The dated items are then sorted by date among the places dated items hold,
    and each undated item keeps its place. A listing whose dates give no direction (none at all, as on every web
    page, or one date throughout) keeps its own order, rows and links as the page has them (r89 #2): one that puts
    its newest first and brings more than PENDING_MAX new items at once loses its newest (a known limit)."""
    if reverse is None:
        reverse = newest_first(d for _, d in items)
    ordered = list(reversed(items)) if reverse else list(items)
    slots = [n for n, (_, d) in enumerate(ordered) if d is not None]
    by_date = sorted(slots, key=lambda n: (ordered[n][1], n))
    result = [item for item, _ in ordered]
    for slot, n in zip(slots, by_date, strict=True):
        result[slot] = ordered[n][0]
    return result


def _clean(text: str) -> str:
    return " ".join(unescape(re.sub(r"<[^<>]*>", " ", text or "")).split())[:TITLE_MAX]


class _Anchors(HTMLParser):
    """Every ``<a href>`` with its text, outside scripts and styles."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag == "a":
            self._href, self._text = dict(attrs).get("href") or None, []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "noscript"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._href is not None:
            self.anchors.append((self._href, " ".join("".join(self._text).split())))
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._href is not None and not self._skip:
            self._text.append(data)


def _feed_items(raw: str, base: str) -> list[Item]:
    parser = _FeedExtractor()
    parser.feed(_STRAY_LT.sub("&lt;", raw[:FEED_PARSE_CHARS]))
    parser.close()
    items = []
    for entry in parser.items:
        ids = [v.strip() for v in (entry.get("guid", ""), entry.get("id", "")) if v.strip()]
        link = entry.get("link", "").strip() or next((i for i in ids if i.startswith("https://")), "")
        title = _clean(entry.get("title", ""))
        key = normalise(urljoin(base, link)) if link else (f"id:{ids[0]}" if ids else f"title:{title}")
        if not title and not link:
            continue
        items.append(Item(fingerprint(key), urljoin(base, link) if link else "", title, entry.get("date", "").strip()))
    return items


def _pick(data: dict[str, Any], exact: tuple[str, ...], suffixes: tuple[str, ...]) -> str:
    """The first non-empty text value among ``exact`` keys, then keys ending in one of ``suffixes``, matched
    without regard to case (gov.cn sends ``TITLE`` and ``URL``); an English variant (``en_title``) first."""
    lowered = {str(k).lower(): v for k, v in data.items()}

    def text(v: Any) -> str:
        return str(v).strip() if isinstance(v, str | int) and not isinstance(v, bool) and str(v).strip() else ""

    for key in exact:
        if text(lowered.get(key)):
            return text(lowered[key])
    keys = sorted(
        (k for k in lowered if k.endswith(suffixes) and text(lowered[k])), key=lambda k: (not k.startswith("en"), k)
    )
    return text(lowered[keys[0]]) if keys else ""


def _listing_cap(items: list[Item]) -> list[Item]:
    """MAX_ITEMS of a listing: its first, or its last when its dates show it puts the oldest first, so the new
    entries an oldest-first API adds at the end are read (code review leo-relevance r91 #4)."""
    if len(items) <= MAX_ITEMS:
        return items
    return items[-MAX_ITEMS:] if direction(parse_date(i.date) for i in items) < 0 else items[:MAX_ITEMS]


def _json_items(data: Any, base: str, depth: int = 0) -> Iterable[Item]:
    if depth > 4:
        return
    if isinstance(data, list):
        for value in data:
            yield from _json_items(value, base, depth + 1)
        return
    if not isinstance(data, dict):
        return
    url = _pick(data, _URL_KEYS, ("_url", "_link", "_href"))
    ident = _pick(data, _ID_KEYS, ("_id",))
    title = _clean(_pick(data, _TITLE_KEYS, ("_title", "_name")))
    if title and (url or ident):
        date = _pick(data, _DATE_KEYS, ("date", "time", "_at"))
        key = normalise(urljoin(base, url)) if url else f"id:{ident}"
        yield Item(fingerprint(key), urljoin(base, url) if url else "", title, date)
        return
    for value in data.values():
        if isinstance(value, dict | list):
            yield from _json_items(value, base, depth + 1)


def _line_items(text: str, base: str, known: set[str]) -> list[Item]:
    items: dict[str, Item] = {}
    for line in text.splitlines():
        clean = " ".join(line.split())
        if len(clean) < MIN_LINE or clean in known:
            continue
        key = "line:" + _DIGITS.sub("#", clean.lower())
        # No address: a row has no link of its own, and the page's address can hold the source's credential.
        items.setdefault(key, Item(fingerprint(key), "", clean[:TITLE_MAX]))
    return list(items.values())


def _html_items(raw: str, base: str, page_text: str = "") -> list[Item]:
    parser = _Anchors()
    parser.feed(raw)
    parser.close()
    origin = urlsplit(base).netloc.lower()
    items: dict[str, Item] = {}
    for href, text in parser.anchors:
        if href.strip().lower().startswith(_SKIP_SCHEMES) or len(text) < MIN_ANCHOR_TEXT:
            continue
        absolute = urljoin(base, href.strip())
        parts = urlsplit(absolute)
        # The page's own links: an item listed here lives on this site (an external link is a share button, a
        # partner logo or a social account); a document host of the same organisation counts too.
        if parts.scheme != "https" or not _same_site(parts.netloc.lower(), origin):
            continue
        key = normalise(absolute)
        items.setdefault(key, Item(fingerprint(key), absolute, _clean(text)))
    linked = list(items.values())
    lines = _line_items(page_text, base, {i.title for i in linked})
    return (linked + lines)[:MAX_ITEMS]


def _same_site(host: str, origin: str) -> bool:
    def site(h: str) -> str:
        labels = h.split(":", maxsplit=1)[0].split(".")
        # example.go.id / example.gov.au / example.co.jp: three labels name the site, else two.
        n = 3 if len(labels) >= 3 and len(labels[-2]) <= 3 and len(labels[-1]) == 2 else 2
        return ".".join(labels[-n:])

    return site(host) == site(origin)


def _distinct(items: list[Item]) -> list[Item]:
    """Items that share an address are told apart by their title: a listing whose every record links to the same
    page (Hong Kong TID's "What's New" links each to ``en/``, Japan Customs' feed two notices to one gazette page)
    would otherwise check as one item, and a later notice behind that address would never be new. A record listed
    twice (an API's "featured" and "items") is one item (code review r93 #4)."""
    once: set[tuple[str, str]] = set()
    kept: list[Item] = []
    for i in items:
        if (i.fp, i.title) not in once:
            once.add((i.fp, i.title))
            kept.append(i)
    counts = Counter(i.fp for i in kept)
    return [replace(i, fp=_titled(i), base=i.fp) if counts[i.fp] > 1 else i for i in kept]


def _titled(item: Item) -> str:
    """The fingerprint ``item`` has while another item shares its address."""
    return fingerprint(f"{item.base or item.fp}|{item.title}")


def extract_items(page: dict[str, Any]) -> list[Item]:
    """The items a fetched page lists, from its raw body: a feed's entries, a JSON API's records (anything with
    a title and an address or id), else the page's same-site links with text."""
    raw = str(page.get("raw") or "")
    base = str(page.get("url") or "")
    ctype = str(page.get("content_type") or "")
    head = raw[:2000].lower()
    if "json" in ctype or raw.lstrip()[:1] in ("{", "["):
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if data is not None:
            # An API's relative links are site paths (Hong Kong TID's "en/tradecircular/..."), not paths beside the
            # JSON file: they resolve against the site's root.
            parts = urlsplit(base)
            # Told apart over the whole scan, then capped, so a record's fingerprint never depends on which
            # records the moving window of an oldest-first listing holds (code review r92 #1).
            return _listing_cap(
                _distinct(list(islice(_json_items(data, f"{parts.scheme}://{parts.netloc}/"), JSON_SCAN)))
            )
    if "<rss" in head or "<feed" in head or "<rdf:rdf" in head:
        return _distinct(_feed_items(raw, base)[:MAX_ITEMS])
    return _html_items(raw, base, str(page.get("text") or ""))


@dataclass(slots=True)
class WatchState:
    """The checkpoint of one source."""

    seen: list[str] = field(default_factory=list)
    pending: list[dict[str, Any]] = field(default_factory=list)
    checked_at: str = ""
    status: str = ""  # "" never checked, "ok", "empty" (no items on the page), "error"
    error: str = ""
    items: int = 0
    dropped: int = 0
    version: int = 0
    # Which address the checkpoint was taken from (a hash): one taken from an earlier address is a new baseline.
    address: str = ""
    # FP_VERSION once a check by this build ran; below it, an item told apart by its title is also seen under its
    # bare fingerprint, so the first check after deploying r94 re-queues nothing (code review r93 #2).
    fp_version: int = 0

    def to_public(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "status": self.status,
            "error": self.error,
            "items": self.items,
            "pending": len(self.pending),
            "dropped": self.dropped,
        }


# The sweep runs every 120 minutes (infra WATCH_INTERVAL_MINUTES): a last check older than three runs and a margin
# means the watcher stalled (a refused sweep in the DLQ, a disabled schedule), so its sources are read by the Scout
# as before instead of skipped as having nothing new (code review leo-relevance r80 #5). The first good check after
# a stall then queues what the Scout read meanwhile: a known limit, as evidence is matched on link and title
# (r81 #3). infra's test_hardening keeps this over three sweep intervals (r81 #4, r82 #3, r83 #6).
WATCH_FRESH = timedelta(hours=7)


def watching(state: WatchState | None, now: datetime) -> bool:
    """Whether a source counts as watched: its last check listed it, and recently."""
    if state is None or state.status != "ok" or not state.checked_at:
        return False
    try:
        return now - parse_iso(state.checked_at) <= WATCH_FRESH
    except ValueError:
        return False


class WatchStore:
    """Checkpoints in the ops table: ``WATCH#<module>`` / ``SRC#<source id>``, one item per source, written under
    a version condition so the watcher and a Scout acknowledging items never overwrite each other."""

    def __init__(self, table: Any) -> None:
        self._t = table

    @staticmethod
    def _key(slug: str, source_id: str) -> dict[str, str]:
        return {"pk": f"WATCH#{slug}", "sk": f"SRC#{source_id}"}

    @staticmethod
    def _state(raw: dict[str, Any] | None) -> WatchState:
        if not raw:
            return WatchState()
        i = _from_ddb(raw)
        return WatchState(
            seen=list(i.get("seen") or []),
            pending=[capped(dict(p)) for p in i.get("pending") or []],  # an earlier build's too (r75 #2)
            checked_at=str(i.get("checked_at", "")),
            status=str(i.get("status", "")),
            error=str(i.get("error", "")),
            items=int(i.get("items", 0)),
            dropped=int(i.get("dropped", 0)),
            version=int(i.get("version", 0)),
            address=str(i.get("address", "")),
            fp_version=int(i.get("fp_version", 0)),
        )

    def get(self, slug: str, source_id: str) -> WatchState:
        return self._state(self._t.get_item(Key=self._key(slug, source_id), ConsistentRead=True).get("Item"))

    def many(self, slug: str, source_ids: list[str], *, consistent: bool = False) -> dict[str, WatchState]:
        """The checkpoints of several sources (one query: the module's partition holds only these).
        ``consistent`` for the admin listing, which reloads right after a reset or an address edit deleted a
        checkpoint (code review leo-relevance r56 #2)."""
        wanted = set(source_ids)
        out: dict[str, WatchState] = {}
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": "pk = :p",
            "ExpressionAttributeValues": {":p": f"WATCH#{slug}"},
            "ConsistentRead": consistent,
        }
        while True:
            res = self._t.query(**kwargs)
            for raw in res.get("Items", []):
                sid = str(raw.get("sk", ""))[4:]
                if sid in wanted:
                    out[sid] = self._state(raw)
            if not res.get("LastEvaluatedKey"):
                return out
            kwargs["ExclusiveStartKey"] = res["LastEvaluatedKey"]

    def put(self, slug: str, source_id: str, state: WatchState) -> bool:
        """Write ``state`` if nobody wrote since it was read (its ``version``); False when someone did."""
        item = {
            **self._key(slug, source_id),
            "seen": state.seen[-SEEN_MAX:],
            "pending": state.pending[-PENDING_MAX:],
            "checked_at": state.checked_at,
            "status": state.status,
            "error": state.error[:300],
            "items": state.items,
            "dropped": state.dropped,
            "address": state.address,
            "fp_version": state.fp_version,
            "version": state.version + 1,
        }
        # A checkpoint read at version v > 0 is written only over that version: one deleted meanwhile (the source
        # deleted, its address changed, Start over) must not come back with the old page's items.
        condition: dict[str, Any] = (
            {"ConditionExpression": "attribute_not_exists(pk)"}
            if state.version == 0
            else {"ConditionExpression": "version = :v", "ExpressionAttributeValues": {":v": state.version}}
        )
        try:
            self._t.put_item(Item=_to_ddb(item), **condition)
        except ClientError as err:
            if err.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        state.version += 1
        return True

    def ack(self, slug: str, source_id: str, fps: Iterable[str]) -> int:
        """Remove the given items from a source's inbox: the Scout finished them. Retries a lost race, and after
        the last one says so: 0 would read as 'nothing to clear' to the model and in the audit row (r87 #7)."""
        done = set(fps)
        for _ in range(5):
            state = self.get(slug, source_id)
            keep = [p for p in state.pending if p.get("fp") not in done]
            removed = len(state.pending) - len(keep)
            if not removed:
                return 0
            state.pending = keep
            if self.put(slug, source_id, state):
                return removed
        raise ConflictError("the inbox changed while it was acknowledged; acknowledge the items again")

    def delete(self, slug: str, source_id: str) -> None:
        self._t.delete_item(Key=self._key(slug, source_id))

    def delete_version(self, slug: str, source_id: str, version: int) -> bool:
        """Delete the checkpoint only while it is still at ``version``; False when it moved on since (code review
        leo-relevance r58 #2)."""
        try:
            self._t.delete_item(
                Key=self._key(slug, source_id),
                ConditionExpression="version = :v",
                ExpressionAttributeValues={":v": version},
            )
        except ClientError as err:
            if err.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            return False
        return True


@dataclass(frozen=True, slots=True)
class CheckResult:
    source_id: str
    status: str
    new: int
    items: int
    error: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "status": self.status,
            "new": self.new,
            "items": self.items,
            "error": self.error,
        }


class SourceWatcher:
    """Checks a module's enabled sources and fills their inboxes."""

    def __init__(
        self,
        store: WatchStore,
        fetcher_factory: Callable[[], Any],
        clock: Clock | None = None,
        workers: int = 16,
        current: Callable[[str, str], Source] | None = None,
    ) -> None:
        self._store = store
        self._fetcher_factory = fetcher_factory
        self._clock = clock or SystemClock()
        self._workers = workers
        # The source as stored now (``ModuleRepository.get_source``), re-read just before a write: one whose
        # address changed, or that was turned off or deleted, during the fetch must not get the old page's items.
        self._current = current
        self._robots: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._robots_lock = threading.Lock()

    def _allowed(self, fetcher: Any, url: str) -> bool:
        """Whether the site's ``robots.txt`` lets this deployment read ``url``, read once per host for the life of
        the watcher (one sweep). No ``robots.txt``, or one that cannot be read, allows everything, as for the
        documentation crawler."""
        host = urlsplit(url).netloc.lower()
        with self._robots_lock:
            parser = self._robots.get(host)
        if parser is None:
            parser = urllib.robotparser.RobotFileParser()
            try:
                body = fetcher.fetch(f"https://{host}/robots.txt", CHECK_DEADLINE_SECONDS)
                parser.parse(str(body.get("text") or "").splitlines())
            except Exception:  # no robots.txt (or unreachable): nothing is disallowed
                parser.parse([])
            with self._robots_lock:
                self._robots[host] = parser
        return parser.can_fetch(ROBOTS_AGENT, url)

    def check_all(self, slug: str, sources: list[Source]) -> list[CheckResult]:
        enabled = [s for s in sources if s.enabled]
        if not enabled:
            return []

        def one(source: Source) -> tuple[CheckResult, Exception | None]:
            try:
                return self.check(slug, source), None
            except Exception as err:  # kept with this source's result, raised once all are checked
                # A permanent refusal, or any other failure of one source (a corrupted checkpoint attribute): the
                # module's other sources and the later modules are still checked and logged (r73 #1, r74 #6).
                return self._refused(source, err), err

        with ThreadPoolExecutor(max_workers=min(self._workers, len(enabled))) as pool:
            done = list(pool.map(one, enabled))
        results = [result for result, _ in done]
        fatal = next((err for _, err in done if err is not None), None)
        if fatal is not None:
            # Every other source is checked and its result kept, for the caller to log before failing the sweep
            # so its alarm fires (code review leo-relevance r72 #4, r73 #1).
            raise SweepRefused(results, fatal) from fatal
        return results

    def check(self, slug: str, source: Source) -> CheckResult:
        """One source's check. A checkpoint read or write the table refuses (throttled) is this source's error,
        checked again next time, never the whole sweep's (code review r15)."""
        try:
            return self._check(slug, source)
        except PutRejected as rejected:  # one page's content never stops the other sources (r75 #2, #3)
            return self._record_rejected(slug, source, rejected.cause)
        except READ_ERRORS as err:  # a timeout or dropped connection too (code review leo-relevance r66 #1)
            # Access denied, a missing table, or any other request the table rejects (a malformed expression or key
            # from a code change) fails the sweep, so its alarm fires (r72 #4, r76 #2).
            if not transient(err):
                raise
            # Only a checkpoint call gets here as transient: the source's own reads handle theirs (_changed, _gone).
            code = error_code(err)
            return CheckResult(source.id, "error", 0, 0, f"the checkpoint could not be read or written ({code})")

    def _record_rejected(self, slug: str, source: Source, err: ClientError) -> CheckResult:
        """The checkpoint as last stored (it fitted), marked as this check's error: the source then shows as not
        watched and the Scout reads it with its own tools, instead of an old 'ok' that drops it from every pass once
        its inbox is cleared (code review leo-relevance r76 #1). Best effort: a refused mark leaves the result."""
        message = f"the checkpoint could not be stored ({error_code(err)})"
        try:
            kept = self._store.get(slug, source.id)
            # No row: the source shows as not watched already, and a mark would make one a delete meanwhile left
            # out (code review leo-relevance r77 #1).
            # Only this address's row: one a check of an address edited meanwhile wrote is left as it is (r78 #2).
            if kept.version and kept.address == fingerprint(normalise(source.address)):
                kept.status, kept.error, kept.checked_at = "error", message, iso(self._clock.now())
                self._store.put(slug, source.id, kept)
        except READ_ERRORS as refused:
            # A refusal that would fail any other check fails the sweep here too (r77 #4); a throttled or lost mark
            # leaves the result, as does another write in between (put then returns False, r78 #5).
            if not transient(refused):
                raise
        return CheckResult(source.id, "error", 0, 0, message)

    @staticmethod
    def _refused(source: Source, err: Exception) -> CheckResult:
        # Named for no one table call: it may be the checkpoint's or the source's read again (code review r74 #5).
        return CheckResult(source.id, "error", 0, 0, f"the check was refused ({error_code(err)})")

    def _check(self, slug: str, source: Source) -> CheckResult:
        # What was there before the fetch: a checkpoint that is gone after it was deleted meanwhile (the address
        # changed, Start over, the source deleted), and the next check takes the clean baseline instead.
        seen = self._store.get(slug, source.id)
        before = seen.version
        fetcher = self._fetcher_factory()
        try:
            try:
                if not self._allowed(fetcher, source.address):
                    raise PermissionError(f"robots.txt does not allow {ROBOTS_AGENT} to read this address")
                page = fetcher.fetch(source.address, CHECK_DEADLINE_SECONDS, keep_raw=True)
                items, error = extract_items(page), ""
            except Exception as err:  # any fetch failure is the source's status, never the whole sweep's
                # Without addresses: a fetch error quotes the stored address, which can hold a credential, and
                # the status reaches the Scout's context (source_list) as well as the Sources table.
                text = _storable(f"{type(err).__name__}: {err}")  # storable as the titles are (r77 #7)
                items, error = [], _URLS.sub("<source address>", text)[:300]
        finally:
            close = getattr(fetcher, "close", None)
            if callable(close):
                close()
        put_tried: list[bool] = []  # set once a write was tried: before that no row of this check can exist (r70 #5)
        try:
            return self._store_result(slug, source, before, seen, items, error, put_tried)
        except READ_ERRORS as err:
            if not before and put_tried and not getattr(err, _CLEANUP_REFUSED, False):
                # A first write can land with every reply lost, and any read or write after it can then be
                # refused: the same cleanup as on the other paths, so a source deleted meanwhile leaves no checkpoint
                # (code review leo-relevance r67 #1, r69 #1). A permanent refusal in the cleanup is raised in place of
                # the first error, so the sweep alarms (r74 #4, r75 #4).
                try:
                    self._sweep_first(slug, source)
                except READ_ERRORS as cleanup:  # only a permanent one: a transient one is retried and logged there
                    raise cleanup from err
            raise

    def _store_result(
        self,
        slug: str,
        source: Source,
        before: int,
        seen: WatchState,
        items: list[Item],
        error: str,
        put_tried: list[bool],
    ) -> CheckResult:
        """Write the check's result, up to three attempts; a table refusal is raised to ``_check``."""
        tried: tuple[WatchState, CheckResult] | None = None  # the last write that failed its condition
        for _ in range(3):
            stored: WatchState | None = None
            if tried is not None:
                stored = self._store.get(slug, source.id)
                if _landed(stored, tried[0]):
                    # This check's own write, landed with its reply lost (the SDK's retry then failed the
                    # condition): done, with the counts of that write, not a second pass that finds every item seen
                    # (code review leo-relevance r67 #4). Decided before the change check, as after the last attempt,
                    # so the same event reads the same on any attempt (r71 #1).
                    return self._own_write(slug, source, tried, stored, len(items))
            # Before every attempt: a disable or address change that lands during the retries counts too.
            changed = self._changed(slug, source)
            if changed:
                if not before:
                    # An earlier attempt's first write may have landed with its reply lost (the SDK's retry then
                    # failed its condition): take that row out too (code review leo-relevance r62 #1).
                    self._sweep_first(slug, source)
                return CheckResult(source.id, "error", 0, len(items), changed)
            state = stored if stored is not None else self._store.get(slug, source.id)
            if before and not state.version:
                return CheckResult(source.id, "error", 0, len(items), "the source changed during the check")
            # A row from another address than the one read before the fetch was written by a check of the
            # source's new address (its version may even match): never emptied and stamped with this one (code
            # review leo-relevance r64 #1). The row read before, written over at its own address (an ack, or this
            # check's put that failed its condition), goes on as before (r65 #3).
            other = state.address and state.address != fingerprint(normalise(source.address))
            if other and state.address != seen.address:
                return CheckResult(source.id, "error", 0, len(items), "the source changed during the check")
            state = self._for_address(state, source.address)
            result = self._apply(source.id, state, items, error)
            first = not state.version
            put_tried.append(True)
            try:
                written = self._store.put(slug, source.id, state)
            except ClientError as err:
                if _content_rejected(err):  # what this write holds, not the table, grant or expression
                    raise PutRejected(err) from err
                raise
            if written:
                # A first checkpoint is written only over no row, which a delete in between does not stop: read
                # the source again and take the row back out if it went meanwhile, so a deleted source or module
                # leaves no checkpoint behind (code review leo-relevance r56 #5).
                # Only when the read shows it gone or changed: a throttled read keeps the checkpoint (r57 #2), and
                # the delete is tried again so a throttled one does not leave the row behind either (r57 #3).
                if first and self._gone(slug, source):
                    self._take_out(slug, source, state.version)
                    return CheckResult(source.id, "error", 0, len(items), "the source changed during the check")
                return result
            tried = (state, result)
        # The last attempt's write may have landed with its reply lost too: read once more, as the next pass would
        # (code review leo-relevance r68 #1).
        if tried is not None:  # pragma: no branch - every pass returns or sets it; the check is for the type
            stored = self._store.get(slug, source.id)
            if _landed(stored, tried[0]):
                return self._own_write(slug, source, tried, stored, len(items))
            if not before:
                self._sweep_first(slug, source)
        return CheckResult(source.id, "error", 0, len(items), "checkpoint was busy; checked again next time")

    def _own_write(
        self, slug: str, source: Source, tried: tuple[WatchState, CheckResult], stored: WatchState, items: int
    ) -> CheckResult:
        """The check's result once its own write is found landed, on any attempt or after the last. The write is
        stored: its counts stand unless the source went meanwhile (deleted or given another address); a throttled
        re-read or a source only turned off keeps it, as a write that replied would (code review r69 #2, r70 #4,
        r71 #1). A first one of a gone source is taken out, as a first write that replied (r56 #5)."""
        if not tried[0].version:
            # A first write: the sweep re-reads the source with retries, as on the change path, so a throttled
            # read does not keep a deleted source's row (code review r72 #2).
            # Its own answer, not a read again that a throttle could refuse after the write landed (r73 #4).
            if self._sweep_first(slug, source):
                return CheckResult(source.id, "error", 0, items, "the source changed during the check")
            return tried[1]
        if self._gone(slug, source):
            return CheckResult(source.id, "error", 0, items, "the source changed during the check")
        return tried[1]

    def _sweep_first(self, slug: str, source: Source) -> bool:
        """Take out a first checkpoint this check may have written, when the source went meanwhile: only a row
        from the address this check fetched, so a new address's checkpoint another check wrote stays (code review
        leo-relevance r63 #1). A refused read is tried again after a short wait, as the delete is, and giving up
        leaves the row and keeps the check's own reason (r63 #4, r64 #4). True when the source went and the row
        was taken out (or its removal given up and logged); a permanent refusal of the delete is raised, marked
        as ``_take_out`` raises it."""
        for attempt in range(5):
            try:
                stored = self._store.get(slug, source.id)
                break
            except READ_ERRORS as err:
                if not transient(err):
                    raise  # a permanent refusal fails the check, so the sweep alarms (code review r74 #4)
                if attempt == 4:
                    refused = {"slug": slug, "source_id": source.id, "read": "checkpoint"}
                    log.warning("watch.sweep_refused %s", json.dumps(refused))
                    return False
                time.sleep(0.2 * (attempt + 1))
        else:  # pragma: no cover - the loop always breaks or returns
            return False
        if not stored.version:
            return True  # already taken out (the source deleted with its checkpoint), as the old re-read found
        if stored.address != fingerprint(normalise(source.address)):
            return False
        # The source read again as the row was: a refused read tried again and logged too (code review r65 #4).
        for attempt in range(5):  # pragma: no branch - the last attempt always breaks or returns
            try:
                if not self._gone_or_refused(slug, source):
                    return False
                break
            except READ_ERRORS as err:
                if not transient(err):
                    raise  # a permanent refusal fails the check, so the sweep alarms (code review r74 #4)
                if attempt == 4:
                    refused = {"slug": slug, "source_id": source.id, "read": "source"}
                    log.warning("watch.sweep_refused %s", json.dumps(refused))
                    return False
                time.sleep(0.2 * (attempt + 1))
        # Logs and returns when it gives up on a passing cause (r64 #4, r71 #4); logs and raises a permanent one.
        self._take_out(slug, source, stored.version)
        return True

    def _gone_or_refused(self, slug: str, source: Source) -> bool:
        """As _gone, but a read the table refuses is raised, for the caller to try again."""
        if self._current is None:
            return False
        try:
            now = self._current(slug, source.id)
        except NotFoundError:
            return True
        return normalise(now.address) != normalise(source.address)

    def _gone(self, slug: str, source: Source) -> bool:
        """The source was deleted or given another address; False when it cannot be read. A source only turned off
        keeps its checkpoint, as on any later check (code review leo-relevance r62 #2)."""
        if self._current is None:
            return False
        try:
            now = self._current(slug, source.id)
        except NotFoundError:
            return True
        except READ_ERRORS as err:
            if not transient(err):
                raise  # access denied on the source: the sweep fails so its alarm fires (code review r73 #3)
            return False
        return normalise(now.address) != normalise(source.address)

    def _take_out(self, slug: str, source: Source, version: int) -> None:
        """Delete the checkpoint this check wrote for a source that went meanwhile, while it is still that write
        (code review leo-relevance r58 #2). Written over since (another check, a Scout ack), the stored row stays
        only when it belongs to the source as it is now: taken from its current address (r60 #1, r62 #2). A
        deleted source's row, or one still holding the old address's items, goes too: whoever wrote it does not
        check again (r59 #2, r61 #2). A refused call is tried again after a short wait (r58 #5, r60 #3), and giving
        up is logged either way (r60 #2, r61 #3): a passing cause then returns, and a permanent one is marked
        (``_CLEANUP_REFUSED``) and raised, so the sweep alarms and the caller's own cleanup does not run it again."""
        for attempt in range(5):
            try:
                if self._store.delete_version(slug, source.id, version):
                    return
                stored = self._store.get(slug, source.id)
                if not stored.version or self._current_row(slug, source, stored):
                    return
                version = stored.version
            except READ_ERRORS as err:
                if not transient(err):
                    # A permanent refusal (access denied, a missing table) is logged and raised, so the sweep
                    # fails and its alarm fires (code review 7d6a3cc1 M2). Marked as the cleanup's own, so the
                    # caller does not run the cleanup again and log it twice (code review 3b248ed0 L1).
                    self._gave_up(slug, source, error_code(err))
                    setattr(err, _CLEANUP_REFUSED, True)
                    raise
                if attempt == 4:
                    # Retries used up on a passing cause: logged once, with the reason, and not raised: a caller's
                    # own cleanup would otherwise run it again (r70 #2, r71 #4).
                    self._gave_up(slug, source, error_code(err))
                    return
                time.sleep(0.2 * (attempt + 1))
        self._gave_up(slug, source, "still written over")

    def _current_row(self, slug: str, source: Source, stored: WatchState) -> bool:
        """The stored checkpoint is the source's as it is now: it still exists and the row was taken from its
        current address. A read the table refuses is raised, for the caller to try again."""
        if self._current is None:
            return False
        try:
            now = self._current(slug, source.id)
        except NotFoundError:
            return False
        return stored.address == fingerprint(normalise(now.address))  # turned off still counts (r62 #2)

    @staticmethod
    def _gave_up(slug: str, source: Source, reason: str) -> None:
        # Plain keys: "module" is a LogRecord attribute, which extra= may not set (code review r61 #1).
        log.warning("watch.cleanup_gave_up %s", json.dumps({"slug": slug, "source_id": source.id, "error": reason}))

    def _changed(self, slug: str, source: Source) -> str:
        """Why the checked page must not be stored, or "". A source that cannot be re-read (throttled) is this
        source's error for this sweep, not the whole sweep's (code review r14)."""
        if self._current is None:
            return ""
        try:
            now = self._current(slug, source.id)
        except NotFoundError:
            return "the source changed during the check"
        except READ_ERRORS as err:
            if not transient(err):
                raise  # a permission gap on the source fails the sweep, not each source quietly (r73 #3)
            return f"the source could not be read again ({error_code(err)})"
        if not now.enabled or normalise(now.address) != normalise(source.address):
            return "the source changed during the check"
        return ""

    @staticmethod
    def _for_address(state: WatchState, address: str) -> WatchState:
        """The checkpoint, emptied (version kept, so the write still lands) when it was taken from another address."""
        digest = fingerprint(normalise(address))
        if state.address and state.address != digest:
            state = WatchState(version=state.version)
        state.address = digest
        return state

    def _apply(self, source_id: str, state: WatchState, items: list[Item], error: str) -> CheckResult:
        now = self._clock.now()
        state.checked_at = iso(now)
        if error:
            state.status, state.error = "error", error
            return CheckResult(source_id, "error", 0, 0, error)
        state.items = len(items)
        if not items:
            # A page that lists nothing (a JavaScript shell, a changed layout) keeps its checkpoint: when the items
            # come back, the ones seen before are not new.
            state.status, state.error = "empty", "the page listed no items"
            return CheckResult(source_id, "empty", 0, 0, state.error)
        first = not state.seen
        seen = set(state.seen)
        fresh_items: list[tuple[Item, datetime | None]] = []
        page_dates = [parse_date(item.date) for item in items]
        legacy = state.fp_version < FP_VERSION
        taken: set[str] = set()
        for item, dated in zip(items, page_dates, strict=True):
            # Seen under either fingerprint, so an item whose address-sibling came or went is not new again (code
            # review r93 #3); a repeat within the page joins once.
            if item.fp in seen or _titled(item) in seen or (legacy and item.base in seen) or item.fp in taken:
                continue
            taken.add(item.fp)
            if first:
                fresh = dated is not None and now - dated <= FIRST_WINDOW
            else:
                fresh = dated is None or now - dated <= STALE
            if fresh:
                fresh_items.append((item, dated))
        found_at = iso(now)
        new = oldest_first(fresh_items, newest_first(page_dates))
        pending_fps = {p.get("fp") for p in state.pending}
        pending = state.pending + [i.to_pending(found_at) for i in new if i.fp not in pending_fps]
        if len(pending) > PENDING_MAX:
            state.dropped += len(pending) - PENDING_MAX
            pending = pending[-PENDING_MAX:]
        state.pending = pending
        page_fps = {i.fp for i in items}
        state.seen = [s for s in state.seen if s not in page_fps] + [i.fp for i in items]
        state.status, state.error, state.fp_version = "ok", "", FP_VERSION
        return CheckResult(source_id, "ok", len(new), len(items))
