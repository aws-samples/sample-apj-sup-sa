# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from insights_radar.core.clock import FixedClock, iso
from insights_radar.core.errors import ConflictError
from insights_radar.modules.model import Source, SourceType
from insights_radar.modules.watch import (
    DATE_MAX,
    FIRST_WINDOW,
    PENDING_MAX,
    SEEN_MAX,
    TITLE_MAX,
    URL_MAX,
    WATCH_FRESH,
    Item,
    SourceWatcher,
    SweepRefused,
    WatchState,
    WatchStore,
    _same_site,
    extract_items,
    fingerprint,
    normalise,
    parse_date,
    watching,
)

FEED = """<?xml version="1.0"?><rss><channel><title>T</title>
<item><title>Fresh rule</title><link>https://gov.example.com/a</link><pubDate>{fresh}</pubDate></item>
<item><title>Old rule</title><link>/b</link><pubDate>Mon, 01 Jan 2024 00:00:00 +0000</pubDate></item>
<item><title>By guid only</title><guid>urn:x:7</guid></item>
<item><title>No link at all</title></item>
<item><description>neither title nor link</description></item>
</channel></rss>"""
ATOM = """<feed><title>A</title><entry><title>Atom entry</title><id>https://gov.example.com/e/1</id>
<updated>2026-10-02T07:00:00Z</updated></entry></feed>"""


def src(sid: str = "s1", address: str = "https://gov.example.com/news", enabled: bool = True) -> Source:
    return Source(sid, "scout", "News", SourceType.WEB_PAGE, address, enabled=enabled)


class Fetcher:
    def __init__(self, pages: dict[str, Any], robots: str | Exception = "") -> None:
        self.pages = pages
        self.robots = robots
        self.robots_reads = 0
        self.closed = 0

    def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
        assert deadline > 0
        if url.endswith("/robots.txt"):
            self.robots_reads += 1
            if isinstance(self.robots, Exception):
                raise self.robots
            return {"text": self.robots}
        assert keep_raw
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page

    def close(self) -> None:
        self.closed += 1


def page(
    raw: str, url: str = "https://gov.example.com/news", ctype: str = "text/html", text: str = ""
) -> dict[str, Any]:
    return {"raw": raw, "url": url, "content_type": ctype, "text": text}


def test_addresses_compare_without_tracking_fragments_or_order() -> None:
    a = normalise("HTTPS://Gov.Example.com/x/?utm_source=m&b=2&a=1#top")
    assert a == normalise("https://gov.example.com/x?a=1&b=2&fbclid=z") == "https://gov.example.com/x?a=1&b=2"
    assert normalise("https://gov.example.com") == "https://gov.example.com/"
    assert len(fingerprint("x")) == 20 and fingerprint("x") != fingerprint("y")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-26", "2026-10-26T00:00:00.000Z"),
        ("2026-10-26T01:02:03", "2026-10-26T01:02:03.000Z"),
        ("2026-10-26T01:02:03+09:00", "2026-10-25T16:02:03.000Z"),
        ("Mon, 26 Oct 2026 01:00:00 +0000", "2026-10-26T01:00:00.000Z"),
        ("Mon, 26 Oct 2026 01:00:00", "2026-10-26T01:00:00.000Z"),
    ],
)
def test_dates_as_feeds_and_apis_state_them(value: str, expected: str) -> None:
    parsed = parse_date(value)
    assert parsed is not None and iso(parsed) == expected


@pytest.mark.parametrize("value", ["", "26 Oct", None, 7, "2026.10.30"])
def test_unreadable_dates_are_none(value: Any) -> None:
    assert parse_date(value) is None


def test_json_api_records_with_an_address_or_an_id() -> None:
    fr = {
        "results": [
            {"title": "Rule A", "html_url": "https://www.federalregister.gov/d/1", "publication_date": "2026-10-01"}
        ]
    }
    au = {"value": [{"id": "F2026L01407", "name": "Autonomous Sanctions", "makingDate": "2026-10-20T00:00:00"}]}
    deep: Any = {"a": [{"b": {"c": [{"d": {"e": {"title": "too deep", "url": "https://x.example.com/1"}}}]}}]}
    items = extract_items(page(json.dumps([fr, au, deep, "skip", {"title": "no id or url"}]), ctype="application/json"))
    assert [(i.title, i.url, i.date) for i in items] == [
        ("Rule A", "https://www.federalregister.gov/d/1", "2026-10-01"),
        ("Autonomous Sanctions", "", "2026-10-20T00:00:00"),
    ]
    assert items[1].fp == fingerprint("id:F2026L01407")


def test_json_fields_in_any_case_with_language_variants_and_site_relative_links() -> None:
    gov_cn = [
        {"TITLE": "State Council notice", "URL": "https://www.gov.cn/zhengce/1.htm", "DOCRELPUBTIME": "2026-10-26"}
    ]
    tid = [
        {
            "date": "2026-10-28",
            "tc_title": "zh",
            "en_title": "Trade circular",
            "en_url": "en/tradecircular/c1.html",
            "id": 7,
        }
    ]
    items = extract_items(
        page(json.dumps(gov_cn + tid), url="https://www.tid.gov.hk/js/data/2026.json", ctype="application/json")
    )
    assert [(i.title, i.url, i.date) for i in items] == [
        ("State Council notice", "https://www.gov.cn/zhengce/1.htm", "2026-10-26"),
        ("Trade circular", "https://www.tid.gov.hk/en/tradecircular/c1.html", "2026-10-28"),
    ]
    assert list(extract_items(page(json.dumps([{"title": True, "id": 1}]), ctype="application/json"))) == []


def test_records_that_share_an_address_stay_distinct() -> None:
    tid = [
        {"date": "2026-10-28", "en_title": "BUD Fund enhancement", "en_url": "en/"},
        {"date": "2026-09-01", "en_title": "FTA with Peru", "en_url": "en/"},
    ]
    items = extract_items(
        page(json.dumps(tid), url="https://www.tid.gov.hk/js/data/whatsnew.json", ctype="application/json")
    )
    assert [i.url for i in items] == ["https://www.tid.gov.hk/en/"] * 2 and len({i.fp for i in items}) == 2
    feed = (
        "<rss><channel>"
        + "".join(
            f"<item><title>Notice {n}</title><link>https://gov.example.com/kokuji.htm</link></item>" for n in (296, 297)
        )
        + "<item><title>Alone</title><link>https://gov.example.com/a</link></item></channel></rss>"
    )
    got = extract_items(page(feed, ctype="text/xml"))
    assert len({i.fp for i in got}) == 3 and got[2].fp == fingerprint(normalise("https://gov.example.com/a"))


def test_text_that_only_looks_like_json_is_read_as_a_page() -> None:
    items = extract_items(page('{"not json <a href="/n/1">A notice title here</a>', ctype="text/html"))
    assert [i.url for i in items] == ["https://gov.example.com/n/1"]


def test_feed_entries_with_link_guid_or_title() -> None:
    items = extract_items(page(FEED.format(fresh="Fri, 02 Oct 2026 06:00:00 +0000"), ctype="text/xml"))
    assert [(i.title, i.url) for i in items] == [
        ("Fresh rule", "https://gov.example.com/a"),
        ("Old rule", "https://gov.example.com/b"),
        ("By guid only", ""),
        ("No link at all", ""),
    ]
    assert items[2].fp == fingerprint("id:urn:x:7") and items[3].fp == fingerprint("title:No link at all")
    atom = extract_items(page(ATOM, ctype="application/atom+xml"))
    assert [(i.title, i.url, i.date) for i in atom] == [
        ("Atom entry", "https://gov.example.com/e/1", "2026-10-02T07:00:00Z")
    ]


def test_page_links_on_the_same_site_and_text_rows() -> None:
    html = """<html><body><script><a href="/s">script link text</a></script>
    <a href="/n/1">Regulation No. 45/2026 on radio equipment</a>
    <a href="https://docs.gov.example.com/n/2">Decree on spectrum fees 2026</a>
    <a href="https://other.example.org/x">Partner site link text</a>
    <a href="http://gov.example.com/insecure">Insecure link text</a>
    <a href="mailto:x@gov.example.com">mail us at this address</a>
    <a href="#top">Back to the top of page</a>
    <a href="/short">Short</a>
    <a>no href anchor text</a></body></html>"""
    text = "Regulation No. 45/2026 on radio equipment\nViewed 845 times by the public this week\nshort line"
    items = extract_items(page(html, text=text))
    assert [i.url for i in items] == [
        "https://gov.example.com/n/1",
        "https://docs.gov.example.com/n/2",
        "",  # a text row has no link of its own (and the page address may hold a credential)
    ]
    assert items[-1].title == "Viewed 845 times by the public this week"
    # The counter is masked: another day's count is the same item.
    again = extract_items(page(html, text="Viewed 912 times by the public this week"))
    assert again[-1].fp == items[-1].fp


def test_sites_with_a_second_level_public_suffix() -> None:
    assert _same_site("jdih.kemendag.go.id", "www.kemendag.go.id")
    assert not _same_site("www.kemenkeu.go.id", "www.kemendag.go.id")
    assert _same_site("www.example.com:443", "news.example.com")


def test_state_public_view() -> None:
    state = WatchState(pending=[{"fp": "a"}], checked_at="t", status="ok", items=3, dropped=1)
    assert state.to_public() == {"checked_at": "t", "status": "ok", "error": "", "items": 3, "pending": 1, "dropped": 1}


def test_store_round_trip_conflict_ack_and_delete(ops_table: Any) -> None:
    store = WatchStore(ops_table)
    assert store.get("scout", "s1") == WatchState()
    state = WatchState(seen=["a", "b"], pending=[{"fp": "a", "url": "u"}, {"fp": "b", "url": "v"}], status="ok")
    assert store.put("scout", "s1", state) and state.version == 1
    stale = WatchState(version=0)
    assert not store.put("scout", "s1", stale)  # someone wrote since it was read
    assert store.many("scout", ["s1", "nope"])["s1"].pending == state.pending
    assert store.ack("scout", "s1", ["a"]) == 1 and [p["fp"] for p in store.get("scout", "s1").pending] == ["b"]
    assert store.ack("scout", "s1", ["zz"]) == 0
    store.delete("scout", "s1")
    assert store.get("scout", "s1") == WatchState()


def test_store_reads_every_page_of_a_module(ops_table: Any) -> None:
    calls: list[dict[str, Any]] = []

    class Paged:
        def query(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            if "ExclusiveStartKey" not in kwargs:
                return {"Items": [{"pk": "WATCH#scout", "sk": "SRC#s1", "status": "ok"}], "LastEvaluatedKey": {"k": 1}}
            return {
                "Items": [
                    {"pk": "WATCH#scout", "sk": "SRC#s2", "status": "error"},
                    {"pk": "WATCH#scout", "sk": "SRC#gone"},
                ]
            }

    got = WatchStore(Paged()).many("scout", ["s1", "s2"])
    assert {k: v.status for k, v in got.items()} == {"s1": "ok", "s2": "error"} and len(calls) == 2


def test_store_raises_other_write_errors_and_gives_up_an_endless_race() -> None:
    boom = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "PutItem")

    class Failing:
        def put_item(self, **_: Any) -> None:
            raise boom

    with pytest.raises(ClientError):
        WatchStore(Failing()).put("scout", "s1", WatchState())

    class Racing(WatchStore):
        def get(self, slug: str, source_id: str) -> WatchState:
            return WatchState(pending=[{"fp": "a"}])

        def put(self, slug: str, source_id: str, state: WatchState) -> bool:
            return False

    # Code review leo-relevance r87 #7: a lost race is said, never a silent 0 that reads as nothing to clear.
    with pytest.raises(ConflictError):
        Racing(None).ack("scout", "s1", ["a"])


def test_first_check_queues_only_todays_items(ops_table: Any, clock: FixedClock) -> None:
    fresh = (clock.now() - timedelta(hours=2)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    fetcher = Fetcher({"https://gov.example.com/news": page(FEED.format(fresh=fresh), ctype="text/xml")})
    store = WatchStore(ops_table)
    watcher = SourceWatcher(store, lambda: fetcher, clock)
    (result,) = watcher.check_all("scout", [src(), src("off", enabled=False)])
    assert result.to_public() == {"source_id": "s1", "status": "ok", "new": 1, "items": 4, "error": ""}
    state = store.get("scout", "s1")
    assert [p["title"] for p in state.pending] == ["Fresh rule"] and len(state.seen) == 4
    assert fetcher.closed == 1 and timedelta(hours=24) == FIRST_WINDOW


def test_later_checks_queue_unseen_items_but_not_an_old_archive(ops_table: Any, clock: FixedClock) -> None:
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=[fingerprint(normalise("https://gov.example.com/a"))], status="ok"))
    recent = (clock.now() - timedelta(days=3)).strftime("%a, %d %b %Y %H:%M:%S +0000")
    fetcher = Fetcher({"https://gov.example.com/news": page(FEED.format(fresh=recent), ctype="text/xml")})
    result = SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    # "Fresh rule" was seen; "Old rule" is from 2024 (an archive coming into view); the undated two are new.
    assert result.new == 2
    titles = [p["title"] for p in store.get("scout", "s1").pending]
    # The page's dated items (seen ones too) show it lists newest first, so its undated new items join from the
    # bottom up, the higher one last (code review r91 #2).
    assert titles == ["No link at all", "By guid only"]
    # The same page again: nothing new, nothing queued twice.
    assert SourceWatcher(store, lambda: fetcher, clock).check("scout", src()).new == 0
    assert len(store.get("scout", "s1").pending) == 2


def test_the_inbox_keeps_the_newest_items_and_counts_the_dropped(ops_table: Any, clock: FixedClock) -> None:
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], pending=[{"fp": f"old{i}"} for i in range(PENDING_MAX)]))
    links = "".join(f'<a href="/n/{i}">Notice number {i} on equipment</a>' for i in range(5))
    fetcher = Fetcher({"https://gov.example.com/news": page(links)})
    SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    state = store.get("scout", "s1")
    assert (
        len(state.pending) == PENDING_MAX
        and state.dropped == 5
        and state.pending[-1]["title"].startswith("Notice number 4")  # undated: in listing order (r89 #1, #2)
    )


def test_dated_items_join_the_inbox_oldest_first_whatever_the_listing_order(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r88 #2, #6, r89 #1: with every new item dated, the inbox's tail is the newest,
    whether the feed lists newest first or oldest first."""
    from datetime import timedelta

    now = clock.now()
    for order in (1, -1):
        store = WatchStore(ops_table)
        store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
        days = list(range(3))[::order]
        entries = "".join(
            f"<item><title>Notice from day {d}</title><link>https://gov.example.com/n/{d}</link>"
            f"<pubDate>{(now - timedelta(days=d)).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate></item>"
            for d in days
        )
        feed = f'<?xml version="1.0"?><rss><channel><title>T</title>{entries}</channel></rss>'
        fetcher = Fetcher({"https://gov.example.com/news": page(feed, ctype="application/rss+xml")})
        SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
        titles = [p["title"] for p in store.get("scout", "s1").pending]
        assert titles == ["Notice from day 2", "Notice from day 1", "Notice from day 0"], order
        store.delete("scout", "s1")


def _items(spec: list[tuple[str, int | None]]) -> list[tuple[Any, Any]]:
    from datetime import UTC, datetime, timedelta

    from insights_radar.modules.watch import Item

    base = datetime(2026, 11, 20, tzinfo=UTC)
    return [
        (Item(fp=name, url=f"https://gov.example.com/{name}", title=name), None if d is None else base + timedelta(d))
        for name, d in spec
    ]


def test_one_undated_item_does_not_turn_off_date_order() -> None:
    """Code review leo-relevance r90 #1: a newest-first feed with one undated entry still ends with its newest."""
    from insights_radar.modules.watch import oldest_first

    newest_first = _items([("d3", 3), ("pinned", None), ("d2", 2), ("d1", 1), ("d0", 0)])
    assert [i.fp for i in oldest_first(newest_first)] == ["d0", "d1", "d2", "pinned", "d3"]
    oldest_listed = _items([("d0", 0), ("d1", 1), ("pinned", None), ("d2", 2)])
    assert [i.fp for i in oldest_first(oldest_listed)] == ["d0", "d1", "pinned", "d2"]


def test_items_of_one_date_end_newest_last_in_a_newest_first_feed() -> None:
    """Code review leo-relevance r90 #2: a date-only feed listed newest first keeps each day's newest at the tail."""
    from insights_radar.modules.watch import oldest_first

    feed = _items([("t-late", 1), ("t-early", 1), ("y-late", 0), ("y-early", 0)])
    assert [i.fp for i in oldest_first(feed)] == ["y-early", "y-late", "t-early", "t-late"]
    assert [i.fp for i in oldest_first(_items([("a", None), ("b", None)]))] == ["a", "b"]  # undated: listing order
    assert oldest_first([]) == []


def test_the_direction_comes_from_the_whole_page() -> None:
    """Code review leo-relevance r91 #1, #2: one new dated item among undated ones, or new items of one date, take
    the direction the page's other (seen) items show."""
    from insights_radar.modules.watch import newest_first, oldest_first

    new = _items([("u3", None), ("u2", None), ("d", 5), ("u1", None)])
    page = [None, None, 5, None, 4, 3, 2, 1]
    assert [i.fp for i in oldest_first(new, newest_first(page))] == ["u1", "d", "u2", "u3"]
    same_day = _items([("a", 1), ("b", 1), ("c", 1)])
    assert [i.fp for i in oldest_first(same_day, newest_first([1, 1, 1, 0, 0]))] == ["c", "b", "a"]
    assert [i.fp for i in oldest_first(same_day)] == ["a", "b", "c"]  # no history, one date: listing order
    assert newest_first([]) is False and newest_first([None, 3, 3]) is False


def test_a_long_oldest_first_json_listing_keeps_its_newest() -> None:
    """Code review leo-relevance r91 #4: an API listing more than MAX_ITEMS records oldest first keeps its last ones,
    where its new records are; a newest-first one keeps its first."""
    import json
    from datetime import UTC, datetime, timedelta

    from insights_radar.modules.watch import JSON_SCAN, MAX_ITEMS

    base = datetime(2025, 1, 1, tzinfo=UTC)

    def records(order: int) -> str:
        days = list(range(MAX_ITEMS + 100))[::order]
        return json.dumps(
            [{"title": f"Notice {d}", "url": f"/n/{d}", "date": (base + timedelta(days=d)).isoformat()} for d in days]
        )

    up = extract_items(page(records(1), ctype="application/json"))
    assert len(up) == MAX_ITEMS and up[-1].title == f"Notice {MAX_ITEMS + 99}" and up[0].title == "Notice 100"
    down = extract_items(page(records(-1), ctype="application/json"))
    assert len(down) == MAX_ITEMS and down[0].title == f"Notice {MAX_ITEMS + 99}"
    assert JSON_SCAN > MAX_ITEMS


def test_a_dated_overflow_keeps_the_newest(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r90 #5: past PENDING_MAX the newest dated items stay, the oldest are dropped."""
    from datetime import timedelta

    now = clock.now()
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    entries = "".join(
        f"<item><title>Notice {n}</title><link>https://gov.example.com/n/{n}</link>"
        f"<pubDate>{(now - timedelta(hours=n)).strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate></item>"
        for n in range(PENDING_MAX + 20)
    )
    feed = f'<?xml version="1.0"?><rss><channel><title>T</title>{entries}</channel></rss>'
    fetcher = Fetcher({"https://gov.example.com/news": page(feed, ctype="application/rss+xml")})
    SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    state = store.get("scout", "s1")
    titles = [p["title"] for p in state.pending]
    assert state.dropped == 20 and titles[-1] == "Notice 0" and titles[0] == f"Notice {PENDING_MAX - 1}"


def test_failures_and_empty_pages_are_the_sources_status(ops_table: Any, clock: FixedClock) -> None:
    store = WatchStore(ops_table)

    class NoClose:
        def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
            if url.endswith("/robots.txt"):
                return {"text": ""}
            raise TimeoutError("read timed out")

    failed = SourceWatcher(store, NoClose, clock).check("scout", src())
    assert failed.status == "error" and failed.error == "TimeoutError: read timed out"

    class Refused:
        def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
            if url.endswith("/robots.txt"):
                return {"text": ""}
            raise RuntimeError(f"{url} returned HTTP 429")

    keyed = SourceWatcher(store, Refused, clock).check(
        "scout", src("s9", "https://gov.example.com/api?api_key=Secret123456")
    )
    assert keyed.error == "RuntimeError: <source address> returned HTTP 429"
    assert store.get("scout", "s1").status == "error"
    blank = Fetcher({"https://gov.example.com/news": page("<html><body><div id=app></div></body></html>")})
    store.put("scout", "s2", WatchState(seen=["kept"]))
    empty = SourceWatcher(store, lambda: blank, clock).check("scout", src("s2"))
    state = store.get("scout", "s2")
    assert empty.status == "empty" and state.seen == ["kept"] and state.error == "the page listed no items"


def test_a_checkpoint_that_stays_busy_is_reported(clock: FixedClock) -> None:
    class Busy(WatchStore):
        def get(self, slug: str, source_id: str) -> WatchState:
            return WatchState()

        def put(self, slug: str, source_id: str, state: WatchState) -> bool:
            return False

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(Busy(None), lambda: fetcher, clock).check("scout", src())
    assert result.status == "error" and "busy" in result.error
    assert SourceWatcher(Busy(None), lambda: fetcher, clock).check_all("scout", []) == []


def test_item_pending_form() -> None:
    assert Item("f", "u", "t", "d").to_pending("now") == {
        "fp": "f",
        "url": "u",
        "title": "t",
        "date": "d",
        "found_at": "now",
    }


def test_a_source_robots_txt_disallows_is_an_error_and_robots_is_read_once_per_host(
    ops_table: Any, clock: FixedClock
) -> None:
    links = '<a href="/n/1">A notice title here</a>'
    pages = {"https://gov.example.com/news": page(links), "https://gov.example.com/other": page(links)}
    fetcher = Fetcher(pages, robots="User-agent: AgenticInsightsRadar\nDisallow: /news\n")
    watcher = SourceWatcher(WatchStore(ops_table), lambda: fetcher, clock, workers=1)
    blocked, allowed = watcher.check_all("scout", [src(), src("s2", "https://gov.example.com/other")])
    assert blocked.status == "error" and "robots.txt does not allow AgenticInsightsRadar" in blocked.error
    assert allowed.status == "ok" and fetcher.robots_reads == 1
    unreadable = Fetcher(pages, robots=TimeoutError("slow"))
    assert SourceWatcher(WatchStore(ops_table), lambda: unreadable, clock).check("scout", src()).status == "ok"


def test_a_checkpoint_deleted_during_a_check_does_not_come_back(ops_table: Any) -> None:
    store = WatchStore(ops_table)
    state = WatchState(seen=["a"], status="ok")
    assert store.put("scout", "s1", state)  # version 1
    store.delete("scout", "s1")  # the source's address changed meanwhile
    assert not store.put("scout", "s1", state)  # the in-flight write, read at version 1
    assert store.get("scout", "s1") == WatchState()


def test_a_checkpoint_from_another_address_is_a_new_baseline(ops_table: Any, clock: FixedClock) -> None:
    store = WatchStore(ops_table)
    old = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    SourceWatcher(store, lambda: old, clock).check("scout", src())
    assert store.get("scout", "s1").seen
    new = Fetcher({"https://gov.example.com/other": page('<a href="/m/2">Another notice title</a>')})
    SourceWatcher(store, lambda: new, clock).check("scout", src(address="https://gov.example.com/other"))
    state = store.get("scout", "s1")
    # The old page's items are gone: the new address starts its own baseline (nothing undated queued).
    assert state.pending == [] and len(state.seen) == 1


def test_a_check_gives_up_when_the_checkpoint_vanished_during_its_fetch(ops_table: Any, clock: FixedClock) -> None:
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["a"], status="ok"))

    class Deleting(Fetcher):
        def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
            if not url.endswith("/robots.txt"):
                store.delete("scout", "s1")  # the address changed while this check fetched the old one
            return super().fetch(url, deadline, keep_raw)

    fetcher = Deleting({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    assert result.status == "error" and "changed during the check" in result.error
    assert store.get("scout", "s1") == WatchState()


def test_a_source_deleted_during_its_first_check_leaves_no_checkpoint(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r56 #5: the source (or its module) is deleted after the check read it again and
    before the first checkpoint landed. The checkpoint is taken back out, so nothing is left behind."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    reads = []

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise NotFoundError("source not found")  # deleted between the read before the put and the put
        return src()

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error" and "changed during the check" in result.error
    assert store.get("scout", "s1") == WatchState()
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_throttled_read_after_the_first_checkpoint_keeps_it(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r57 #2: the source is still there; only its re-read was refused."""
    from botocore.exceptions import ClientError

    store = WatchStore(ops_table)
    reads = []

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem")
        return src()

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "ok"
    assert store.get("scout", "s1").version == 1


def test_a_refused_cleanup_delete_is_tried_again(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code review leo-relevance r57 #3: a throttled delete of a deleted source's first checkpoint is retried."""
    from botocore.exceptions import ClientError

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    reads, deletes = [], []
    real_delete = store.delete_version

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise NotFoundError("source not found")
        return src()

    def delete(slug: str, source_id: str, version: int) -> bool:
        deletes.append(source_id)
        if len(deletes) == 1:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "DeleteItem")
        return real_delete(slug, source_id, version)  # r60 #4: the real result

    store.delete_version = delete  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)  # r59 #4
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error" and len(deletes) == 2
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_delete_version_removes_only_the_version_given(ops_table: Any) -> None:
    """Code review leo-relevance r58 #2: only the version this check wrote is taken out."""
    store = WatchStore(ops_table)
    state = WatchState(seen=["a"], status="ok")
    store.put("scout", "s1", state)  # v1, this check's
    store.put("scout", "s1", state)  # v2, another check's
    assert store.delete_version("scout", "s1", 1) is False
    assert store.get("scout", "s1").version == 2
    assert store.delete_version("scout", "s1", 2) is True
    assert store.get("scout", "s1") == WatchState()


def test_a_deleted_sources_checkpoint_written_over_meanwhile_is_still_taken_out(
    ops_table: Any, clock: FixedClock
) -> None:
    """Code review leo-relevance r59 #2: another check (or an ack) wrote over the first checkpoint before the
    cleanup; the row is still a deleted source's, so the version now stored goes too."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    reads = []
    real_put = store.put

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        ok = real_put(slug, source_id, state)
        if ok and state.version == 1:
            real_put(slug, source_id, WatchState(seen=["x"], version=1))  # the other check's v2
        return ok

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise NotFoundError("source not found")
        return src()

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error"
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_moved_sources_newer_checkpoint_is_kept_by_the_cleanup(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r60 #1: the address changed during the first check, and a check of the new
    address wrote over the old one's checkpoint. That row is the new address's and stays."""
    store = WatchStore(ops_table)
    reads = []
    real_put = store.put
    moved = src(address="https://gov.example.com/other")

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        ok = real_put(slug, source_id, state)
        if ok and state.version == 1:
            new = fingerprint(normalise(moved.address))
            real_put(slug, source_id, WatchState(seen=["new"], address=new, version=1))  # the new address's v2
        return ok

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        return src() if len(reads) == 1 else moved

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error"
    assert store.get("scout", "s1").version == 2 and store.get("scout", "s1").seen == ["new"]


def test_a_moved_sources_checkpoint_acked_meanwhile_still_holds_the_old_items_and_goes(
    ops_table: Any, clock: FixedClock
) -> None:
    """Code review leo-relevance r61 #2: a Scout ack wrote over the first checkpoint, keeping the old address's
    digest and items. The source moved, so that row is not the source's as it is now and is taken out."""
    store = WatchStore(ops_table)
    reads = []
    real_put = store.put
    moved = src(address="https://gov.example.com/other")

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        ok = real_put(slug, source_id, state)
        if ok and state.version == 1:
            acked = store.get(slug, source_id)
            acked.pending = []
            real_put(slug, source_id, acked)  # the ack's v2, old digest kept
        return ok

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        return src() if len(reads) == 1 else moved

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_cleanup_that_gives_up_logs_and_does_not_crash_the_sweep(
    ops_table: Any, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review leo-relevance r61 #1: the give-up log uses keys a LogRecord accepts."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    reads = []
    real_put = store.put

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise NotFoundError("source not found")
        return src()

    def never(slug: str, source_id: str, version: int) -> bool:
        real_put(slug, source_id, store.get(slug, source_id))  # written over before every delete
        return False

    store.delete_version = never  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error"
    assert "watch.cleanup_gave_up" in caplog.text


def test_a_first_write_whose_reply_was_lost_is_taken_out_when_the_source_goes(
    ops_table: Any, clock: FixedClock
) -> None:
    """Code review leo-relevance r62 #1: the first put lands, its reply is lost (the retry fails its condition),
    and the source is deleted before the next attempt. The row that landed is taken out."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put = store.put
    gone = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)  # deleted right after the write landed
        return False  # the reply was lost: the retry failed its condition

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    store.put = lost  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error"
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_source_turned_off_during_its_first_check_keeps_its_checkpoint(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r62 #2: only a deleted or moved source is gone, as on any later check."""
    from dataclasses import replace as dc_replace

    store = WatchStore(ops_table)
    reads = []

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        return src() if len(reads) == 1 else dc_replace(src(), enabled=False)

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert store.get("scout", "s1").version == 1


def test_a_check_of_the_old_address_leaves_the_new_addresss_checkpoint(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r64 #1: during the fetch of address A the source moves to B, its row is deleted,
    and a check of B writes version 1. The A check must not empty that row and stamp it with A."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["a"], status="ok", address=fingerprint(normalise(src().address))))
    new = fingerprint(normalise("https://gov.example.com/other"))

    class Moving(Fetcher):
        def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
            if not url.endswith("/robots.txt"):
                store.delete("scout", "s1")  # update_source on the move
                store.put("scout", "s1", WatchState(seen=["b"], pending=[], status="ok", address=new))  # B's v1
            return super().fetch(url, deadline, keep_raw)

    fetcher = Moving({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    assert result.status == "error" and "changed during the check" in result.error
    stored = store.get("scout", "s1")
    assert stored.version == 1 and stored.address == new and stored.seen == ["b"]


def test_a_refused_sweep_read_is_tried_again_and_logged_once(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review leo-relevance r64 #4: the sweep's read of a lost-reply first checkpoint is retried like the
    delete, and a cleanup that gives up logs one warning, not two."""
    from botocore.exceptions import ClientError

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put, real_get = store.put, store.get
    gone: list[bool] = []
    gets: list[int] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        return False

    def get(slug: str, source_id: str) -> WatchState:
        if gone:
            gets.append(1)
            if len(gets) == 1:
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        return real_get(slug, source_id)

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    store.put, store.get = lost, get  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})

    # Giving up: every delete refused. Only cleanup_gave_up is logged.
    gone.clear()
    gets.clear()
    caplog.clear()

    def refused(slug: str, source_id: str, version: int) -> bool:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "DeleteItem")

    store.delete_version = refused  # type: ignore[method-assign]
    SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert caplog.text.count("watch.cleanup_gave_up") == 1 and "watch.sweep_refused" not in caplog.text


def test_a_sweep_read_refused_every_time_leaves_the_row_and_logs(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from botocore.exceptions import ClientError

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put, real_get = store.put, store.get
    gone: list[bool] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        return False

    def get(slug: str, source_id: str) -> WatchState:
        if gone:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        return real_get(slug, source_id)

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    store.put, store.get = lost, get  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    # The landed check reads the row first (r71 #1): refused, that is the check's error, and the sweep still runs.
    assert result.status == "error" and "ThrottlingException" in result.error
    assert "watch.sweep_refused" in caplog.text and '"read": "checkpoint"' in caplog.text  # r66 #5
    assert "Item" in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_an_ack_on_the_row_read_before_the_fetch_does_not_stop_the_check(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r65 #3: the row read before the fetch is from another address (its delete failed
    on the move); a Scout ack writes over it at that address meanwhile. The check goes on and takes a new baseline."""
    store = WatchStore(ops_table)
    old = fingerprint(normalise("https://gov.example.com/before"))
    store.put("scout", "s1", WatchState(seen=["b"], status="ok", address=old))

    class Acking(Fetcher):
        def fetch(self, url: str, deadline: float, keep_raw: bool = False) -> dict[str, Any]:
            if not url.endswith("/robots.txt"):
                store.put("scout", "s1", store.get("scout", "s1"))  # the ack's v2, same address
            return super().fetch(url, deadline, keep_raw)

    fetcher = Acking({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    assert result.status == "ok"
    assert store.get("scout", "s1").address == fingerprint(normalise(src().address))


def test_a_refused_source_read_in_the_sweep_is_tried_again(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code review leo-relevance r65 #4: the sweep's re-read of the source is retried, as its row read is."""
    from botocore.exceptions import ClientError

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put = store.put
    gone: list[bool] = []
    reads: list[int] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        return False

    def current(slug: str, source_id: str) -> Source:
        if not gone:
            return src()
        reads.append(1)
        if len(reads) == 2:  # the sweep's first read of the source, after _changed's
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        raise NotFoundError("source not found")

    store.put = lost  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert len(reads) == 3
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_network_error_on_the_table_is_the_sources_error_not_the_sweeps(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review leo-relevance r66 #1: a timeout or dropped connection is not a ClientError. It stays this
    source's error, the re-read after the first checkpoint keeps it, and the sweep's retries cover it too."""
    from botocore.exceptions import ReadTimeoutError

    from insights_radar.core.errors import NotFoundError

    timeout = ReadTimeoutError(endpoint_url="https://dynamodb.example")
    store = WatchStore(ops_table)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})

    def refused_put(slug: str, source_id: str, state: WatchState) -> bool:
        raise timeout

    real_put = store.put
    store.put = refused_put  # type: ignore[method-assign]
    result = SourceWatcher(store, lambda: fetcher, clock).check("scout", src())
    assert result.status == "error" and "ReadTimeoutError" in result.error
    store.put = real_put  # type: ignore[method-assign]

    # The re-read after the first checkpoint times out: the checkpoint stays, as on a throttled read.
    reads: list[int] = []

    def current(slug: str, source_id: str) -> Source:
        reads.append(1)
        if len(reads) > 1:
            raise timeout
        return src()

    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "ok" and store.get("scout", "s1").version == 1
    store.delete("scout", "s1")

    # The sweep's source re-read times out every time: given up and logged, with which read it was.
    gone: list[bool] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        return False

    calls: list[int] = []

    def deleted(slug: str, source_id: str) -> Source:
        if not gone:
            return src()
        calls.append(1)
        if len(calls) == 1:
            raise NotFoundError("source not found")  # _changed
        raise timeout

    store.put = lost  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    result = SourceWatcher(store, lambda: fetcher, clock, current=deleted).check("scout", src())
    assert result.status == "error"
    assert '"read": "source"' in caplog.text


def test_a_first_write_that_times_out_after_landing_is_taken_out_when_the_source_went(
    ops_table: Any, clock: FixedClock
) -> None:
    """Code review leo-relevance r67 #1: the first put lands but every reply is lost, so it raises a network error.
    The source was deleted meanwhile; the row that landed is taken out before the error is reported."""
    from botocore.exceptions import ReadTimeoutError

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put = store.put
    gone: list[bool] = []

    def timed_out(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        raise ReadTimeoutError(endpoint_url="https://dynamodb.example")

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    store.put = timed_out  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error" and "ReadTimeoutError" in result.error
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_permanent_table_error_is_not_retried(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review leo-relevance r67 #3: access denied fails the same way again, so the sweep gives up at once."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put, real_get = store.put, store.get
    gone: list[bool] = []
    gets: list[int] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, state)
        gone.append(True)
        return False

    def get(slug: str, source_id: str) -> WatchState:
        if gone:
            gets.append(1)
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
        return real_get(slug, source_id)

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    sleeps: list[float] = []
    store.put, store.get = lost, get  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", sleeps.append)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    # Access denied fails the check (r72 #4), after one refused read and one sweep read, never retried.
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert gets == [1, 1] and sleeps == []
    assert "watch.sweep_refused" not in caplog.text  # raised, not logged (r74 #4)


def test_a_write_whose_reply_was_lost_reports_its_own_counts(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r67 #4: the write landed, its reply was lost and the SDK's retry failed its
    condition. The check is done with that write's counts, not a second pass that finds every item seen."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["a"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    puts: list[int] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        from dataclasses import replace as dc_replace

        puts.append(1)
        real_put(slug, source_id, dc_replace(state))  # landed; the caller's state is left as a lost reply leaves it
        return False

    store.put = lost  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.status == "ok" and result.new == 1, result
    assert puts == [1] and store.get("scout", "s1").version == 2


def test_a_lost_reply_on_the_last_attempt_is_still_recognised(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r68 #1: two attempts lose real races to acks, the third lands with its reply
    lost. The row is read once more after the loop, so the check reports its own write, not 'busy'."""
    from dataclasses import replace as dc_replace

    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["a"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    puts: list[int] = []

    def racing(slug: str, source_id: str, state: WatchState) -> bool:
        puts.append(1)
        if len(puts) < 3:
            real_put(slug, source_id, store.get(slug, source_id))  # an ack wins the race
            return False
        real_put(slug, source_id, dc_replace(state))  # landed, reply lost
        return False

    store.put = racing  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.status == "ok" and result.new == 1, result
    assert len(puts) == 3


def test_a_refused_read_after_a_lost_first_write_still_sweeps_a_gone_source(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code review leo-relevance r69 #1: every first put lands with its reply lost, the source is deleted, and the
    read after the last attempt is refused. The check's error still takes the landed row out."""
    from dataclasses import replace as dc_replace

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put, real_get = store.put, store.get
    puts: list[int] = []
    gone: list[bool] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        puts.append(1)
        if len(puts) == 3:
            real_put(slug, source_id, dc_replace(state))
            gone.append(True)
        return False

    reads: list[int] = []

    def get(slug: str, source_id: str) -> WatchState:
        if gone:
            reads.append(1)
            if len(reads) == 1:  # the read after the loop
                raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        return real_get(slug, source_id)

    def current(slug: str, source_id: str) -> Source:
        if gone:
            raise NotFoundError("source not found")
        return src()

    store.put, store.get = lost, get  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error" and "ThrottlingException" in result.error
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def test_a_lost_reply_on_the_last_attempt_stands_unless_the_source_went(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r69 #2 and r70 #4: after the loop, the landed write keeps its counts for a source
    only turned off (it is stored, as a write that replied would be), and is an error for one deleted meanwhile."""
    from dataclasses import replace as dc_replace

    from insights_radar.core.errors import NotFoundError

    for went, status in ((False, "ok"), (True, "error")):
        ops_table.delete_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})
        store = WatchStore(ops_table)
        store.put("scout", "s1", WatchState(seen=["a"], status="ok", address=fingerprint(normalise(src().address))))
        real_put = store.put
        puts: list[int] = []

        def racing(slug: str, source_id: str, state: WatchState) -> bool:
            puts.append(1)
            if len(puts) < 3:
                real_put(slug, source_id, store.get(slug, source_id))
                return False
            real_put(slug, source_id, dc_replace(state))
            return False

        def current(slug: str, source_id: str, went: bool = went) -> Source:
            if len(puts) < 3:
                return src()
            if went:
                raise NotFoundError("source not found")
            return dc_replace(src(), enabled=False)

        store.put = racing  # type: ignore[method-assign]
        fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
        result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
        assert result.status == status, (went, result)


def test_a_refused_first_read_does_not_sweep(
    ops_table: Any, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review leo-relevance r70 #5: before any write is tried no row of this check can exist, so a refused
    read is reported without a sweep or its warning."""
    store = WatchStore(ops_table)
    calls: list[int] = []

    def get(slug: str, source_id: str) -> WatchState:
        calls.append(1)
        if len(calls) > 1:  # the read before the fetch passes; the next one is refused for good
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
        return WatchState()

    store.get = get  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError):  # access denied fails the sweep (r72 #4)
        SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert len(calls) == 2 and "watch.sweep_refused" not in caplog.text


def test_a_lost_reply_then_a_source_turned_off_keeps_the_stored_write(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r71 #1: the landed check comes before the change check on every attempt, so a
    source only turned off keeps its stored write's counts whichever attempt lost its reply."""
    from dataclasses import replace as dc_replace

    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["a"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    puts: list[int] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        puts.append(1)
        real_put(slug, source_id, dc_replace(state))
        return False

    def current(slug: str, source_id: str) -> Source:
        return src() if not puts else dc_replace(src(), enabled=False)

    store.put = lost  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "ok" and result.new == 1 and puts == [1], result


def test_a_landed_first_write_of_a_source_deleted_meanwhile_goes_even_on_a_throttled_read(
    ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code review leo-relevance r72 #2: the landed path of a first write sweeps with retries, so a throttled
    source read does not keep a deleted source's row."""
    from dataclasses import replace as dc_replace

    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    real_put = store.put
    landed: list[bool] = []

    def lost(slug: str, source_id: str, state: WatchState) -> bool:
        real_put(slug, source_id, dc_replace(state))
        landed.append(True)
        return False

    reads: list[int] = []

    def current(slug: str, source_id: str) -> Source:
        if not landed:
            return src()
        reads.append(1)
        if len(reads) == 1:
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
        raise NotFoundError("source not found")

    store.put = lost  # type: ignore[method-assign]
    monkeypatch.setattr("insights_radar.modules.watch.time.sleep", lambda _s: None)
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error"
    assert "Item" not in ops_table.get_item(Key={"pk": "WATCH#scout", "sk": "SRC#s1"})


def _denied(op: str) -> ClientError:
    return ClientError({"Error": {"Code": "AccessDeniedException"}}, op)


def test_a_permanent_refusal_checks_every_other_source_before_it_is_raised(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r73 #1: one source's permanent refusal is raised after the module's other sources
    are checked, with every result, so the caller can log them and still check the later modules."""
    store = WatchStore(ops_table)
    real_get = store.get

    def get(slug: str, source_id: str) -> WatchState:
        if source_id == "bad":
            raise _denied("GetItem")
        return real_get(slug, source_id)

    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    store.get = get  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    watcher = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src(sid))
    with pytest.raises(SweepRefused) as raised:
        watcher.check_all("scout", [src("bad"), src("s1")])
    by_id = {r.source_id: r for r in raised.value.results}
    assert by_id["s1"].status == "ok" and by_id["s1"].new == 1
    assert by_id["bad"].status == "error" and "AccessDeniedException" in by_id["bad"].error
    assert isinstance(raised.value.cause, ClientError) and str(raised.value) == "AccessDeniedException"


def test_a_link_over_the_byte_cap_is_left_out_never_cut(clock: FixedClock) -> None:
    """Code review leo-relevance r74 #1, #2: the cap counts bytes, and a link over it is left out (a cut one is
    broken for the Scout); the date is cut as text."""
    at = iso(clock.now())
    ascii_ok = "https://gov.example.com/" + "q" * (URL_MAX - 24)
    assert Item("fp", ascii_ok, "T").to_pending(at)["url"] == ascii_ok
    wide = "https://gov.example.com/" + "\u6cd5" * 400  # 1224 bytes in UTF-8, 424 characters
    pending = Item("fp", wide, "T", "d" * 500).to_pending(at)
    assert pending["url"] == "" and len(pending["date"]) == DATE_MAX


def test_a_worst_case_checkpoint_fits_the_table_item_limit(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r74 #1: PENDING_MAX items with the longest link, title and date the caps allow,
    with SEEN_MAX fingerprints, is still stored (the table refuses an item over 400 KB)."""
    at = iso(clock.now())
    url = "https://gov.example.com/" + "q" * (URL_MAX - 24)
    title = "\U0001d11e" * TITLE_MAX  # 4 bytes a character
    date = "\U0001d11e" * DATE_MAX  # the title and date caps count characters: 4 bytes each at worst
    pending = [Item(fingerprint(f"p{i}"), url, title, date).to_pending(at) for i in range(PENDING_MAX)]
    seen = [fingerprint(f"s{i}") for i in range(SEEN_MAX)]
    store = WatchStore(ops_table)
    error = "\U0001d11e" * 300  # the longest error a check stores, at 4 bytes a character
    state = WatchState(seen=seen, pending=pending, status="error", error=error, address=fingerprint("a"))
    assert store.put("scout", "s1", state)
    assert len(store.get("scout", "s1").pending) == PENDING_MAX


TOO_BIG = "Item size has exceeded the maximum allowed size"


def test_a_write_the_table_rejects_for_its_content_is_the_sources_error(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r75 #2, #3: a ValidationException is about what one page made the write hold, so
    it is that source's own error, never a refusal that stops the other sources."""
    store = WatchStore(ops_table)

    def put(*args: Any, **kwargs: Any) -> bool:
        raise ClientError({"Error": {"Code": "ValidationException", "Message": TOO_BIG}}, "PutItem")

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.status == "error" and result.error == "the checkpoint could not be stored (ValidationException)"


def test_a_lone_surrogate_in_a_json_item_is_stored(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r75 #1, #3, r76 #3, #4: a JSON escape such as \\ud800 in a title is replaced;
    in a link (fragment or query) the page still lists, and the link is left out and marked, never rewritten
    into another address. The table write then succeeds."""
    raw = (
        '[{"title": "A notice \\ud800 title here", "url": "/n/1#x\\ud800"},'
        ' {"title": "Second notice", "url": "/n/2?q=\\ud800b"}, {"title": "Third notice", "url": "/n/3"}]'
    )
    items = extract_items({"raw": raw, "url": "https://gov.example.com/api", "content_type": "application/json"})
    assert len(items) == 3 and all("\ud800" not in i.title for i in items)
    at = iso(clock.now())
    pending = [i.to_pending(at) for i in items]
    assert [p["url"] for p in pending] == ["", "", "https://gov.example.com/n/3"]
    assert [bool(p.get("url_dropped")) for p in pending] == [True, True, False]
    store = WatchStore(ops_table)
    assert store.put("scout", "s1", WatchState(pending=pending, status="ok", address=fingerprint("a")))
    assert fingerprint("x\ud800") and normalise("https://gov.example.com/a?q=\ud800")  # never raise


def test_a_rejected_write_marks_the_source_as_not_watched(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r76 #1: the checkpoint the table rejects is this source's error, and the row as
    last stored is marked with it, so source_list no longer counts the source as watched."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    calls: list[int] = []

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        calls.append(1)
        if len(calls) == 1:  # this check's own write
            raise ClientError({"Error": {"Code": "ValidationException", "Message": TOO_BIG}}, "PutItem")
        return real_put(slug, source_id, state)  # the mark

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.status == "error" and result.error == "the checkpoint could not be stored (ValidationException)"
    stored = store.get("scout", "s1")
    assert stored.status == "error" and stored.seen == ["x"] and stored.error == result.error


def test_a_rejected_read_fails_the_check(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r76 #2: a ValidationException from any call but the checkpoint write (a malformed
    key or expression from a code change) fails the sweep, so its alarm fires."""
    store = WatchStore(ops_table)

    def get(slug: str, source_id: str) -> WatchState:
        raise ClientError({"Error": {"Code": "ValidationException"}}, "GetItem")

    store.get = get  # type: ignore[method-assign]
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: None, clock, current=lambda slug, sid: src()).check("scout", src())


def test_a_put_rejected_for_its_expression_fails_the_check(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r77 #2: a ValidationException from the checkpoint write that is not about what it
    holds (a malformed condition from a code change) fails the sweep, so its alarm fires."""
    store = WatchStore(ops_table)

    def put(*args: Any, **kwargs: Any) -> bool:
        message = "Invalid ConditionExpression: An expression attribute value used in expression is not defined"
        raise ClientError({"Error": {"Code": "ValidationException", "Message": message}}, "PutItem")

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())


def test_a_rejected_write_of_a_source_deleted_meanwhile_leaves_no_row(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r77 #1: with no row left to mark (the source deleted in between), the mark writes
    none, so a deleted source leaves no checkpoint behind."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    calls: list[int] = []

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        calls.append(1)
        if len(calls) == 1:
            store._t.delete_item(Key=store._key(slug, source_id))  # the delete lands, then the write is rejected
            raise ClientError({"Error": {"Code": "ValidationException", "Message": TOO_BIG}}, "PutItem")
        return real_put(slug, source_id, state)

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.error == "the checkpoint could not be stored (ValidationException)" and calls == [1]
    assert not store.get("scout", "s1").version


@pytest.mark.parametrize(
    ("code", "raised"),
    [
        ("AccessDeniedException", True),
        ("ValidationException", True),
        ("ProvisionedThroughputExceededException", False),
    ],
)
def test_a_refused_mark_fails_only_on_a_permanent_refusal(
    ops_table: Any, clock: FixedClock, code: str, raised: bool
) -> None:
    """Code review leo-relevance r77 #4: a mark the table refuses for good (access, a missing table) fails the
    sweep as any other check's would; a throttled one, or another write in between, leaves the result."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    calls: list[int] = []

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise ClientError({"Error": {"Code": "ValidationException", "Message": TOO_BIG}}, "PutItem")
        raise ClientError({"Error": {"Code": code, "Message": "refused"}}, "PutItem")

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    watcher = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src())
    if raised:
        with pytest.raises(ClientError):
            watcher.check("scout", src())
    else:
        assert watcher.check("scout", src()).error == "the checkpoint could not be stored (ValidationException)"
    assert calls == [1, 1]


def test_a_lone_surrogate_never_makes_two_links_one() -> None:
    """Code review leo-relevance r77 #3: a surrogate is kept as its own bytes, never replaced with '?', which
    would split the path and give another link the same fingerprint."""
    base = "https://gov.example.com/n/"
    keys = {
        normalise(base + "a"),
        normalise(base + "a\ud800"),
        normalise(base + "2?q=\ud800b"),
        normalise(base + "2?q=\udc00b"),
        normalise(base + "2?q=b"),
    }
    assert len(keys) == 5 and "%ED%A0%80" in normalise(base + "2?q=\ud800b")


def test_a_query_keeps_the_address_every_stored_fingerprint_has() -> None:
    """Code review leo-relevance r79 #2: normalise makes the address stored fingerprints were made from, so a
    deploy re-queues nothing; a query escape that is no UTF-8 reads as U+FFFD, as before (a known limit, r78 #3)."""
    assert normalise("https://a.gov.tw/n?b=2&q=%E6%97%A5&utm_source=x") == "https://a.gov.tw/n?b=2&q=%E6%97%A5"
    assert normalise("https://a.gov.tw/n?q=\u65e5+x") == "https://a.gov.tw/n?q=%E6%97%A5+x"
    assert normalise("https://a.gov.tw/n?q=%A4%A4") == "https://a.gov.tw/n?q=%EF%BF%BD%EF%BF%BD"


def test_a_rejected_write_never_marks_another_addresss_row(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r78 #2: a row a check of an address edited meanwhile wrote is left as it is."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    real_put = store.put
    calls: list[int] = []

    def put(slug: str, source_id: str, state: WatchState) -> bool:
        calls.append(1)
        if len(calls) == 1:  # the edit lands: the new address's check wrote its own row
            store._t.delete_item(Key=store._key(slug, source_id))
            real_put(slug, source_id, WatchState(seen=["y"], status="ok", address=fingerprint("other")))
            raise ClientError({"Error": {"Code": "ValidationException", "Message": TOO_BIG}}, "PutItem")
        return real_put(slug, source_id, state)

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.error == "the checkpoint could not be stored (ValidationException)" and calls == [1]
    kept = store.get("scout", "s1")
    assert kept.status == "ok" and kept.seen == ["y"]


def test_a_fetch_error_with_a_lone_surrogate_is_stored(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r77 #7: the fetch error is made storable as titles are, so the real error, not
    a rejected write, is what the source shows."""

    class Broken:
        def fetch(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise ValueError("bad text \ud800 here")

    store = WatchStore(ops_table)
    watcher = SourceWatcher(store, Broken, clock, current=lambda slug, sid: src())
    watcher._allowed = lambda fetcher, address: True  # type: ignore[method-assign]
    result = watcher.check("scout", src())
    assert result.status == "error" and "\ud800" not in result.error and result.error.startswith("ValueError")
    assert store.get("scout", "s1").error == result.error


def test_an_earlier_builds_pending_is_capped_when_read(ops_table: Any) -> None:
    """Code review leo-relevance r75 #2: entries a build without caps stored come back within them, so carrying
    them forward cannot grow the checkpoint past the item limit."""
    store = WatchStore(ops_table)
    long = {"fp": "a", "url": "https://gov.example.com/" + "q" * 3000, "title": "t" * 900, "date": "d" * 200}
    store._t.put_item(Item={**store._key("scout", "s1"), "version": 1, "seen": [], "pending": [long, {"fp": "b"}]})
    loaded = store.get("scout", "s1").pending
    assert loaded[0]["url"] == "" and len(loaded[0]["title"]) == TITLE_MAX and len(loaded[0]["date"]) == DATE_MAX
    assert loaded[1] == {"fp": "b"}  # only the keys an entry has


def test_any_failure_of_one_source_is_raised_after_the_others(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r74 #6, #5: an unexpected error in one source (a corrupted checkpoint attribute)
    keeps the other sources' results and is raised once all are checked, named for no one table call."""
    store = WatchStore(ops_table)
    real_get = store.get

    def get(slug: str, source_id: str) -> WatchState:
        if source_id == "bad":
            raise ValueError("invalid literal for int()")
        return real_get(slug, source_id)

    store.get = get  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    watcher = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src(sid))
    with pytest.raises(SweepRefused) as raised:
        watcher.check_all("scout", [src("bad"), src("s1")])
    by_id = {r.source_id: r for r in raised.value.results}
    assert by_id["s1"].status == "ok" and by_id["bad"].error == "the check was refused (ValueError)"
    assert isinstance(raised.value.cause, ValueError)


@pytest.mark.parametrize("first", [True, False])
def test_a_permanent_refusal_reading_the_source_again_fails_the_check(
    ops_table: Any, clock: FixedClock, first: bool
) -> None:
    """Code review leo-relevance r73 #3: access denied on re-reading the source (the change check, and the gone
    check of a landed first write) is raised, so the sweep fails and its alarm fires, not a quiet error."""
    store = WatchStore(ops_table)
    if not first:
        store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))

    def current(slug: str, source_id: str) -> Source:
        raise _denied("GetItem")

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())


def test_a_throttled_source_read_again_is_still_the_sources_error(ops_table: Any, clock: FixedClock) -> None:
    """r73 #3 keeps a throttle a per-source error, checked again next time."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))

    def current(slug: str, source_id: str) -> Source:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")

    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert result.status == "error" and "ThrottlingException" in result.error


def test_the_watchers_source_reads_without_a_source_reader(ops_table: Any, clock: FixedClock) -> None:
    """Coverage: with no source reader, nothing counts as gone, refused or the source's current row."""
    watcher = SourceWatcher(WatchStore(ops_table), lambda: None, clock)
    assert watcher._gone_or_refused("scout", src()) is False
    assert watcher._current_row("scout", src(), WatchState(version=1)) is False


def test_a_deleted_source_is_gone_and_a_throttled_one_is_not(ops_table: Any, clock: FixedClock) -> None:
    """Coverage: a source not found is gone on both reads; a throttled read is not gone (r73 #3 keeps it the
    source's own error), while _gone_or_refused raises it for its caller to try again."""
    from insights_radar.core.errors import NotFoundError

    def missing(slug: str, source_id: str) -> Source:
        raise NotFoundError("source not found")

    def throttled(slug: str, source_id: str) -> Source:
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")

    store = WatchStore(ops_table)
    assert SourceWatcher(store, lambda: None, clock, current=missing)._gone_or_refused("scout", src()) is True
    assert SourceWatcher(store, lambda: None, clock, current=throttled)._gone("scout", src()) is False
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: None, clock, current=throttled)._gone_or_refused("scout", src())


def test_a_first_sweep_finds_its_row_already_taken_out(ops_table: Any, clock: FixedClock) -> None:
    """Coverage of r73 #4: no row left (the source deleted with its checkpoint) is the source gone."""
    watcher = SourceWatcher(WatchStore(ops_table), lambda: None, clock, current=lambda slug, sid: src())
    assert watcher._sweep_first("scout", src()) is True


def test_a_refused_versioned_delete_is_raised(ops_table: Any) -> None:
    """Coverage: only a failed version condition is 'moved on'; any other refusal goes to the caller."""
    from unittest.mock import patch

    store = WatchStore(ops_table)
    with (
        patch.object(store._t, "delete_item", side_effect=_denied("DeleteItem")),
        pytest.raises(ClientError),
    ):
        store.delete_version("scout", "s1", 1)


def test_a_source_read_again_compares_its_address(ops_table: Any, clock: FixedClock) -> None:
    """Coverage: a source still there is gone only when given another address; access denied is raised."""
    store = WatchStore(ops_table)
    same = SourceWatcher(store, lambda: None, clock, current=lambda slug, sid: src())
    moved = SourceWatcher(
        store, lambda: None, clock, current=lambda slug, sid: src(address="https://gov.example.com/x")
    )
    assert same._gone_or_refused("scout", src()) is False and moved._gone_or_refused("scout", src()) is True

    def denied(slug: str, source_id: str) -> Source:
        raise _denied("GetItem")

    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: None, clock, current=denied)._gone("scout", src())


def test_a_first_sweep_keeps_a_row_from_another_address_or_of_a_source_still_there(
    ops_table: Any, clock: FixedClock
) -> None:
    """Coverage of _sweep_first: a row taken from another address is another check's, and a row of a source that is
    still there is kept; neither is taken out."""
    store = WatchStore(ops_table)
    store.put(
        "scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise("https://other.example")))
    )
    watcher = SourceWatcher(store, lambda: None, clock, current=lambda slug, sid: src())
    assert watcher._sweep_first("scout", src()) is False
    store.delete("scout", "s1")
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    assert watcher._sweep_first("scout", src()) is False and store.get("scout", "s1").version


def test_a_landed_first_write_of_a_source_still_there_keeps_its_result(ops_table: Any, clock: FixedClock) -> None:
    """Coverage of r73 #4: the sweep finds the source still there, so the write's own result stands."""
    from insights_radar.modules.watch import CheckResult

    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    stored = store.get("scout", "s1")
    ok = CheckResult("s1", "ok", 2, 3)
    watcher = SourceWatcher(store, lambda: None, clock, current=lambda slug, sid: src())
    assert watcher._own_write("scout", src(), (WatchState(), ok), stored, 3) is ok


def test_a_checkpoint_busy_on_every_attempt_is_reported_busy(ops_table: Any, clock: FixedClock) -> None:
    """Coverage of r68 #1: a source with a checkpoint whose three writes all lose a real race (none of them landed)
    is busy, checked again next time, and no sweep runs (it is not a first write)."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    store.put = lambda *a, **k: False  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    result = SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert result.status == "error" and "busy" in result.error


def test_a_permanent_refusal_in_the_first_write_cleanup_is_raised(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r75 #4: the first write times out (transient), and the cleanup's read is refused
    for good: that refusal is raised in place of the timeout, so the sweep alarms for the access gap."""
    from botocore.exceptions import ReadTimeoutError

    store = WatchStore(ops_table)
    real_get = store.get
    gets: list[int] = []

    def get(slug: str, source_id: str) -> WatchState:
        gets.append(1)
        if len(gets) > 2:  # the read before the fetch and the attempt's read pass; the cleanup's is refused
            raise _denied("GetItem")
        return real_get(slug, source_id)

    def put(*args: Any, **kwargs: Any) -> bool:
        raise ReadTimeoutError(endpoint_url="https://dynamodb")

    store.get, store.put = get, put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError) as raised:
        SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())
    assert "AccessDenied" in str(raised.value) and isinstance(raised.value.__cause__, ReadTimeoutError)


def test_a_first_sweep_raises_a_permanent_refusal_reading_the_source(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r74 #4: the source read again for the sweep is refused for good: raised."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))

    def denied(slug: str, source_id: str) -> Source:
        raise _denied("GetItem")

    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: None, clock, current=denied)._sweep_first("scout", src())


def test_a_write_refused_for_access_fails_the_check(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r76 #2: only a write rejected for what it holds is the source's own; access denied
    on the write fails the sweep."""
    store = WatchStore(ops_table)

    def put(*args: Any, **kwargs: Any) -> bool:
        raise _denied("PutItem")

    store.put = put  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: fetcher, clock, current=lambda slug, sid: src()).check("scout", src())


def test_a_source_counts_as_watched_only_while_its_last_check_is_recent() -> None:
    """Code review leo-relevance r80 #5: a stalled watcher (a refused sweep, a disabled schedule) leaves every
    source to the Scout's own tools instead of skipped as having nothing new."""
    from datetime import UTC, datetime

    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    ok = WatchState(status="ok", checked_at=iso(now - WATCH_FRESH))
    assert watching(ok, now)
    assert not watching(WatchState(status="ok", checked_at=iso(now - WATCH_FRESH - WATCH_FRESH)), now)
    assert not watching(WatchState(status="error", checked_at=iso(now)), now)
    assert not watching(WatchState(status="ok", checked_at=""), now) and not watching(None, now)
    assert not watching(WatchState(status="ok", checked_at="not a date"), now)


def test_a_moving_json_window_keeps_each_records_fingerprint() -> None:
    """Code review leo-relevance r92 #1: records sharing an address are told apart over the whole scan, so a record
    keeps its fingerprint as an oldest-first listing's kept window moves past its sibling."""
    import json
    from datetime import UTC, datetime, timedelta

    from insights_radar.modules.watch import MAX_ITEMS

    base = datetime(2025, 1, 1, tzinfo=UTC)

    def listing(n: int) -> list[Any]:
        rows = [
            {"title": f"Notice {d}", "url": f"/n/{d // 2}", "date": (base + timedelta(days=d)).isoformat()}
            for d in range(n)
        ]
        return extract_items(page(json.dumps(rows), ctype="application/json"))

    before = {i.title: i.fp for i in listing(MAX_ITEMS + 1)}
    after = {i.title: i.fp for i in listing(MAX_ITEMS + 3)}
    # Notice 400 was alone and gains its sibling 401 in the later listing: that re-fingerprint is how a new record
    # behind an address is told apart, whatever the window.
    kept = (set(before) & set(after)) - {f"Notice {MAX_ITEMS}"}
    assert kept and all(before[t] == after[t] for t in kept)
    assert "Notice 2" in before and "Notice 2" not in after  # the window moved past Notice 2, Notice 3's sibling
    assert before["Notice 3"] == after["Notice 3"]


def _json_page(records: list[dict[str, str]] | dict[str, Any]) -> Fetcher:
    import json

    return Fetcher({"https://gov.example.com/news": page(json.dumps(records), ctype="application/json")})


def _record(title: str, path: str, clock: FixedClock) -> dict[str, str]:
    return {"title": title, "url": path, "date": clock.now().isoformat()}


def test_an_edge_of_calendar_date_is_no_date(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r93 #1: a date with no UTC time is undated, not a failed sweep."""
    assert parse_date("0001-01-01T00:00:00+01:00") is None and parse_date("9999-12-31T23:59:59-01:00") is None
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    records = [{"title": "Odd date", "url": "/o/1", "date": "0001-01-01T00:00:00+01:00"}]
    out = SourceWatcher(store, lambda: _json_page(records), clock).check("scout", src())
    assert out.status == "ok" and out.new == 1


def test_a_pair_that_loses_a_sibling_is_not_new_again(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r93 #3, #4: two records behind one address stay seen when one leaves the listing; a
    record listed twice in one response joins once."""
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=["x"], status="ok", address=fingerprint(normalise(src().address))))
    a, b, c = _record("Notice A", "/g/1", clock), _record("Notice B", "/g/1", clock), _record("Other", "/o/2", clock)
    watcher = SourceWatcher(store, lambda: fetcher, clock)
    fetcher = _json_page({"featured": [c], "items": [a, b, c]})
    assert watcher.check("scout", src()).new == 3
    assert [p["title"] for p in store.get("scout", "s1").pending].count("Other") == 1
    fetcher = _json_page([a, c])
    assert watcher.check("scout", src()).new == 0
    assert store.get("scout", "s1").fp_version == 2


def test_the_first_check_after_the_fingerprint_change_requeues_nothing(ops_table: Any, clock: FixedClock) -> None:
    """Code review leo-relevance r93 #2: a checkpoint an earlier build wrote holds bare fingerprints; an item now told
    apart by its title is seen under its bare one on that first check, and a later sibling is new after it."""
    bare = fingerprint(normalise("https://gov.example.com/g/1"))
    store = WatchStore(ops_table)
    store.put("scout", "s1", WatchState(seen=[bare], status="ok", address=fingerprint(normalise(src().address))))
    a, b = _record("Notice A", "/g/1", clock), _record("Notice B", "/g/1", clock)
    watcher = SourceWatcher(store, lambda: fetcher, clock)
    fetcher = _json_page([a, b])
    assert watcher.check("scout", src()).new == 0  # accepted: B, first seen with this check, is taken as A's
    fetcher = _json_page([a, b, _record("Notice C", "/g/1", clock)])
    assert watcher.check("scout", src()).new == 1


def test_dates_with_a_zone_but_no_time_and_edge_dates() -> None:
    """Code review leo-relevance r94 #2, #3: a date with a zone is its midnight there; a lowercase z is a Z; a time
    with no UTC value is undated on every path."""
    from datetime import UTC, datetime

    assert parse_date("2026-10-26+08:00") == datetime(2026, 10, 25, 16, tzinfo=UTC)
    assert parse_date("2026-10-26Z") == datetime(2026, 10, 26, tzinfo=UTC)
    assert parse_date("2026-10-26T10:00:00z") == datetime(2026, 10, 26, 10, tzinfo=UTC)
    assert parse_date("Fri, 31 Dec 9999 23:30:00 -0100") is None
    assert parse_date("Mon, 26 Oct 2026 10:00:00 +0200") == datetime(2026, 10, 26, 8, tzinfo=UTC)


def test_zones_without_colon_or_minutes_and_rfc2822_small_years() -> None:
    """Code review leo-relevance r95 #1, #2."""
    from datetime import UTC, datetime

    east = datetime(2026, 10, 25, 16, tzinfo=UTC)
    assert parse_date("2026-10-26+08") == east and parse_date("2026-10-26+0800") == east
    assert parse_date("2026-10-26-0500") == datetime(2026, 10, 26, 5, tzinfo=UTC)
    assert parse_date("2026-10-26 10:00:00") == datetime(2026, 10, 26, 10, tzinfo=UTC)
    assert parse_date("2026-10-26x10:00") is None
    assert parse_date("Mon, 01 Jan 0001 00:00:00 +0100") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-10-26T10:00:00Z", "2026-10-26T10:00:00"),
        ("2026-10-26T10:00:00z", "2026-10-26T10:00:00"),
        ("2026-10-26t10:00:00+02:00", "2026-10-26T08:00:00"),
        ("2026-10-26 10:00:00+02:00", "2026-10-26T08:00:00"),
        ("2026-10-26", "2026-10-26T00:00:00"),
        ("2026-10-26T10:00:00", "2026-10-26T10:00:00"),
        ("2026-10-26 10:00:00", "2026-10-26T10:00:00"),
        ("20261026", "2026-10-26T00:00:00"),
        ("20261026T1000", "2026-10-26T10:00:00"),
        ("20261026T100000Z", "2026-10-26T10:00:00"),
        ("2026-10-26+08:00", "2026-10-25T16:00:00"),
        ("2026-10-26+0800", "2026-10-25T16:00:00"),
        ("2026-10-26+08", "2026-10-25T16:00:00"),
        ("2026-10-26-0500", "2026-10-26T05:00:00"),
        ("2026-10-26Z", "2026-10-26T00:00:00"),
        ("20261026+08:00", "2026-10-25T16:00:00"),
        ("20261026Z", "2026-10-26T00:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 +0200", "2026-10-26T08:00:00"),
        ("Mon, 26 Oct 26 10:00:00 +0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 26 10:00:00 -0000", "2026-10-26T10:00:00"),
        ("26 Oct 26 10:00 +0000", "2026-10-26T10:00:00"),
        ("0001-01-01T00:00:00+01:00", None),
        ("9999-12-31T23:59:59-01:00", None),
        ("Fri, 31 Dec 9999 23:30:00 -0100", None),
        ("Mon, 01 Jan 0001 00:00:00 +0100", None),
        ("Mon, 01 Jan 001 00:00:00 +0100", None),
        ("2026-10-26x10:00", None),
        ("2026-10-26x10:00Z", None),
        ("2026-10-26+10:00Z", None),
        ("2026-10-26+08:", None),
        ("Oct 26 2026 10:00:00 +0000", None),
        ("Mon Oct 26 10:00:00 2026", None),
        ("Mon, Oct 26 0026 10:00:00 +0000", None),
        ("Oct 26 0026 10:00:00 +0000", None),
        ("26 October 0026 10:00:00 +0000", None),
        ("26-Oct-0026 10:00:00 +0000", None),
        ("Mon Oct 26 10:00:00 0026", None),
        ("Mon, 26 Oct 1 10:00:00 +0000", None),
        ("Mon, 26 Oct 0 10:00:00 +0000", None),
        ("Mon, 1 Oct 26 10:00:00 +0000", "2026-10-01T10:00:00"),
        ("Mon, 26 Oct 2026 9.05.00 +0000", "2026-10-26T09:05:00"),
        ("Mon, 26 Oct 2026 10:00:00-0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 GMT-0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 -0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 GMT", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 EST", "2026-10-26T15:00:00"),
        ("Mon, 26 Oct 2026 10:00:00", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 CEST", None),
        ("Mon, 26 Oct 2026 10:00:00 +05:30", None),
        ("Mon, 26 Oct 2026 10:00:00 +08", None),
        ("Mon, 26 Oct 2026 10:00:00 GMT+1", None),
        ("Mon Oct 26 10:00:00 CEST 2026", None),
        ("Mon, 26 Oct 2026 10:00:00 CEST +0200", None),
        ("Mon, 26 Oct 2026 10:00:00 +08 (x)", None),
        ("Mon, 26 Oct 2026 10:00 PM +0000", None),
        ("Mon, 26 Oct 2026 10:00:00 08", None),
        ("Mon, 26 Oct 2026 10:00:00 0530", None),
        ("Mon, 26 Oct 26 10:00:00 2026", None),
        ("Mon, 26 Oct 999 10:00:00 +0000", None),
        ("Mon, 26 Oct 126 10:00:00 +0000", None),
        ("Mon, 26 Oct 0026 10:00:00 +2026", None),
        ("Mon, 26 Oct 2026 10:00:00 GMT+0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 UTC+0200", "2026-10-26T08:00:00"),
        ("26 October 2026 10:00 +0000", "2026-10-26T10:00:00"),
        ("26 Octember 2026 10:00 +0000", None),
        ("Mon, 30 Feb 2026 10:00:00 +0000", None),
        ("Mon, 26 Oct 70 10:00:00 +0000", "1970-10-26T10:00:00"),
        ("2026-13-45Z", None),
        ("2026-13-45", None),
        ("Mon, 26 Oct 2026 10:00:00 +9959", None),
        ("Mon, 26 Oct 2026 10:00:00 -9999", None),
        ("Mon, 26 Oct 2026 10:00:00 +0099", None),
        ("Mon, 26 Oct 2026 10:00:00 +1400", "2026-10-25T20:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 -0500", "2026-10-26T15:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 gmt", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 est", "2026-10-26T15:00:00"),
        ("mon, 26 oct 2026 10:00:00 z", "2026-10-26T10:00:00"),
        ("Mon,26 Oct 2026 10:00:00 +0000", "2026-10-26T10:00:00"),
        ("Mon , 26 Oct 2026 10:00:00 +0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 23:59:60 +0000", "2026-10-26T23:59:59"),
        ("Xyz, 26 Oct 2026 10:00:00 +0000", None),
        ("Mon, 26 Oct \uff12\uff10\uff12\uff16 10:00:00 +0000", None),
        ("Mon, 26 Oct 2026 10:00:00 UT", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 UTC", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 EDT", "2026-10-26T14:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 CST", "2026-10-26T16:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 CDT", "2026-10-26T15:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 MST", "2026-10-26T17:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 MDT", "2026-10-26T16:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 PST", "2026-10-26T18:00:00"),
        ("Mon, 26 Oct 2026 10:00:00 PDT", "2026-10-26T17:00:00"),
        ("Mon, 26 Oct 2026 10:00:61 +0000", None),
        ("Mon, 26 Oct 2026 10:00:99 GMT", None),
        ("Mon, 26 Oct 2026 10:30:60 +0000", "2026-10-26T10:30:59"),
        ("Mon, 26 Oct 2026\xa010:00:00 +0000", "2026-10-26T10:00:00"),
        ("Mon, 01 Jan 1000 00:30:00 +0100", "0999-12-31T23:30:00"),
        ("2026-10-26+08:99", None),
        ("2026-10-26+2300", None),
        ("2026-10-26+14:00", "2026-10-25T10:00:00"),
        ("2026-10-26T10:00:00+0899", None),
        ("2026-10-26T10:00:00+23:00", None),
        ("2026-10-26T10:00:00+14:00", "2026-10-25T20:00:00"),
        ("2026-10-26T10:00:00-05:30", "2026-10-26T15:30:00"),
        ("2026-10-26 10:00:00-05:00", "2026-10-26T15:00:00"),
        ("2026-10-26 10:00:00-0500", None),
        ("2026-10-26", "2026-10-26T00:00:00"),
        ("2026-10-26T10:00:00+08:00:99", None),
        ("2026-10-26T10:00:00-00:00:99", None),
        ("2026-10-26T10:00:00+14:00:59", None),
        ("2026-10-26T10:00:00+08:00:00", None),
        ("0999-12-31T23:30:00Z", "0999-12-31T23:30:00"),
        ("2016-12-31T23:59:60Z", "2016-12-31T23:59:59"),
        ("2016-12-31T23:59:60.5+00:00", "2016-12-31T23:59:59.500000"),
        ("20161231T235960Z", "2016-12-31T23:59:59"),
        ("2016-12-31T23:59:60", "2016-12-31T23:59:59"),
        ("2016-12-31T23:60:00Z", None),
        ("Mon, 26 Oct 2026 10:00:00\u202f+0000", "2026-10-26T10:00:00"),
        ("Mon, 26 Oct 2026 10:00:00\u2009GMT", "2026-10-26T10:00:00"),
        ("2026-10-26\xa010:00:00Z", "2026-10-26T10:00:00"),
        ("2026-10-26T10:00:00 +08:00", None),
        ("2026-10-26T10:00:00.5 +08:00", None),
        ("2026-10-26T10:00:60 +08:00", None),
        ("2026-10-26 10:00:60 -0500", None),
        ("2026-10-26T10:00:00\t+08:00", None),
        ("2026-10-26T10:00:00 Z", None),
        ("2026-10-26T10:00:60+08:00", "2026-10-26T02:00:59"),
        ("2026-10-26T10.5Z", None),
        ("2026-10-26T10:30.5Z", None),
        ("20261026T1030.5Z", None),
        ("20261026T10.25-05:00", None),
        ("2026-10-26T10:30,25+08:00", None),
        ("2026-10-26T10:00:00.Z", None),
        ("2026-10-26T24:00:00Z", None),
        ("2026-10-26T24Z", None),
        ("2026-10-26T24:00:00+14:00", None),
        ("2026-10-26T10Z", "2026-10-26T10:00:00"),
        ("2026-10-26T10:30Z", "2026-10-26T10:30:00"),
        ("20261026T103015,5Z", "2026-10-26T10:30:15.500000"),
        ("2026-10-26T10:30:15.123456+05:30", "2026-10-26T05:00:15.123456"),
        ("2026-W43-1T10:00Z", "2026-10-19T10:00:00"),
        ("2026-10-26 2026", None),
        ("2026-10-26 10", None),
        ("20261026 1030", None),
        ("20261026 10:30", None),
        ("2026-10-26 10:30", "2026-10-26T10:30:00"),
        ("2026-W43T10:00Z", None),
        ("2026-W43 10", None),
        ("2026W43T10Z", None),
        ("2026-W43", "2026-10-19T00:00:00"),
        ("2026W431T1000Z", "2026-10-19T10:00:00"),
        ("20261026T10:30:00Z", None),
        ("2026-10-26T1030Z", None),
        ("2026-10-26T10:00:00+0800", None),
        ("20261026T1030+08:00", None),
        ("20261026T1030+0800", "2026-10-26T02:30:00"),
        ("2026-10-26T10:00:00,Z", None),
        ("2026-1010Z", None),
        ("202610-26+08", None),
        ("soon", None),
        ("", None),
    ],
)
def test_parse_date_forms(text: str, expected: str | None) -> None:
    """Code review leo-relevance r93-r96: every date form a feed or API states, and the ones that are no date."""
    from datetime import UTC, datetime

    want = None if expected is None else datetime.fromisoformat(expected).replace(tzinfo=UTC)
    assert parse_date(text) == want


def test_a_permanent_refusal_in_the_gone_source_cleanup_is_raised(ops_table: Any, clock: FixedClock) -> None:
    """Code review 7d6a3cc1 M2: a delete the table refuses for good fails the sweep instead of only a log line;
    a passing cause that outlasts the retries is still only logged."""
    from unittest.mock import patch

    store = WatchStore(ops_table)
    watcher = SourceWatcher(store, lambda: None, clock, current=lambda slug, sid: src())
    with patch.object(store, "delete_version", side_effect=_denied("DeleteItem")), pytest.raises(ClientError):
        watcher._take_out("scout", src(), 1)
    busy = ClientError({"Error": {"Code": "ThrottlingException"}}, "DeleteItem")
    with patch.object(store, "delete_version", side_effect=busy), patch("time.sleep"):
        watcher._take_out("scout", src(), 1)  # logged, not raised


def test_a_permanent_cleanup_refusal_through_check_runs_the_cleanup_once(
    ops_table: Any, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Code review 3b248ed0 L1: a source deleted during its first check whose checkpoint delete is refused for good
    fails the check, with one delete and one cleanup_gave_up line, not a second cleanup run."""
    from insights_radar.core.errors import NotFoundError

    store = WatchStore(ops_table)
    reads: list[str] = []
    deletes: list[int] = []

    def current(slug: str, source_id: str) -> Source:
        reads.append(source_id)
        if len(reads) > 1:
            raise NotFoundError("source not found")
        return src()

    def refused(slug: str, source_id: str, version: int) -> bool:
        deletes.append(version)
        raise _denied("DeleteItem")

    store.delete_version = refused  # type: ignore[method-assign]
    fetcher = Fetcher({"https://gov.example.com/news": page('<a href="/n/1">A notice title here</a>')})
    with pytest.raises(ClientError):
        SourceWatcher(store, lambda: fetcher, clock, current=current).check("scout", src())
    assert len(deletes) == 1
    assert caplog.text.count("watch.cleanup_gave_up") == 1
