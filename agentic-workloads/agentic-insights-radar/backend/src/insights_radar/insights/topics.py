# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Topic watches: the internal radar's topic subscriptions (its subscriptions.ts and subscriptions-notifier.ts).

A reader names a topic in their own words instead of picking records one by one. New records near it are found
in two layers, as the internal radar has them:

1. The topic's embedding against the search index: records whose cosine similarity is at least the watch's
   threshold (default 0.30, which keeps recall high and leaves precision to the judge).
2. At delivery time only, one batched relevance judge over those records (``topic_judge.py``), which falls back to
   layer 1 when it cannot run. The in-app digest and ``simulate`` show layer 1 and say so.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Key

from insights_radar.core.clock import Clock, iso, parse_iso
from insights_radar.core.dynamo import Query
from insights_radar.core.errors import NotFoundError, RateLimitedError, ValidationError
from insights_radar.graph.model import Node
from insights_radar.graph.registry import NodeType
from insights_radar.graph.repository import GraphRepository
from insights_radar.graph.search import Embedder, HybridSearch, VectorIndex, embedder_fingerprint
from insights_radar.insights.topic_judge import MAX_CANDIDATES, Candidate, TopicJudge

log = logging.getLogger(__name__)

TOPIC_MAX = 500
DEFAULT_THRESHOLD = 0.30
MAX_TOPICS = 20
# Nearest records read per topic before the window and the reader's view thin them out.
CANDIDATES = 100
JUDGE_SECONDS = 40  # of the sender's 75 s to build a digest; a judge call may take up to 30 s more
JUDGE_CALL_SECONDS = 35  # the most one judge call may take (its 30 s read timeout) and a margin
VECTOR_CACHE = 256  # topic embeddings kept per warm container
PER_TOPIC = 10
# The record types a topic can cover: the conclusions a digest lists, and the evidence and entities behind them.
TOPIC_TYPES: tuple[NodeType, ...] = (
    NodeType.SIGNAL,
    NodeType.TREND,
    NodeType.GAP,
    NodeType.CONTENT_IDEA,
    NodeType.INSIGHT,
    NodeType.FACT,
    NodeType.OPINION,
    NodeType.EVENT,
    NodeType.ADOPTION,
    NodeType.SENTIMENT,
)
_KEYS = frozenset({"topic", "threshold", "similarity_threshold", "types", "knowledge_types", "label"})
_SIMULATE_KEYS = frozenset({"topic", "threshold", "similarity_threshold", "types", "knowledge_types", "since"})
LABEL_MAX = 200


@dataclass(frozen=True, slots=True)
class TopicWatch:
    id: str
    topic: str
    threshold: float
    types: tuple[NodeType, ...]
    label: str
    at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "topic": self.topic,
            "threshold": self.threshold,
            "types": [t.value for t in self.types],
            "label": self.label,
            "at": self.at,
        }


def _echo(value: Any, limit: int = 40) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _known(body: Mapping[str, Any], allowed: frozenset[str], what: str) -> None:
    unknown = sorted(str(k) for k in body if k not in allowed)
    if unknown:
        raise ValidationError(f"{what}: unknown field(s) {', '.join(_echo(k) for k in unknown[:5])}")


def _topic(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("topic is required: a short description of what to watch for")
    text = " ".join(raw.split())
    if len(text) > TOPIC_MAX:
        raise ValidationError(f"topic is too long (at most {TOPIC_MAX} characters)")
    return text


def _threshold(body: Mapping[str, Any]) -> float:
    raw = body.get("threshold", body.get("similarity_threshold"))
    if raw is None:
        return DEFAULT_THRESHOLD
    if isinstance(raw, bool) or not isinstance(raw, int | float) or not 0.0 <= float(raw) <= 1.0:
        raise ValidationError("threshold must be a number from 0 to 1")
    return round(float(raw), 3)


def _types(body: Mapping[str, Any]) -> tuple[NodeType, ...]:
    raw = body.get("types", body.get("knowledge_types"))
    if raw is None:
        return TOPIC_TYPES
    if not isinstance(raw, list) or not raw:
        raise ValidationError("types must be a non-empty list of record types")
    allowed = {t.value: t for t in TOPIC_TYPES}
    bad = [v for v in raw if not isinstance(v, str) or v not in allowed]
    if bad:
        raise ValidationError(
            f"types: unknown value(s) {', '.join(repr(_echo(b)) for b in bad[:5])}; allowed: {', '.join(allowed)}"
        )
    return tuple(t for t in TOPIC_TYPES if t.value in raw)


def _label(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str) or len(raw) > LABEL_MAX:
        raise ValidationError(f"label must be text of at most {LABEL_MAX} characters")
    return raw.strip()


def parse_topic(body: Mapping[str, Any]) -> tuple[str, float, tuple[NodeType, ...], str]:
    """A new topic watch's fields, checked. ``similarity_threshold`` and ``knowledge_types`` are the internal
    radar's names and are taken too; any other unknown field is refused rather than silently ignored (its QA-114)."""
    _known(body, _KEYS, "topic watch")
    return _topic(body.get("topic")), _threshold(body), _types(body), _label(body.get("label"))


@dataclass(frozen=True, slots=True)
class TopicMatch:
    node: Node
    similarity: float


class TopicMatcher:
    """Layer 1: the records near a topic in the search index, newest first, as the reader may see them."""

    def __init__(self, graph: GraphRepository, index: VectorIndex, embedder: Embedder) -> None:
        self._graph = graph
        self._index = index
        self._embedder = embedder
        self._vectors: OrderedDict[str, list[float]] = OrderedDict()

    def _vector(self, topic: str) -> list[float]:
        key = f"{embedder_fingerprint(self._embedder) or ''}\n{topic}"
        # One embedding per topic however many readers watch it, kept for the warm container's later digests;
        # bounded, least recently used out first, since previews of new wordings add to it (code review 4ff7d95d #10).
        vector = self._vectors.get(key)
        if vector is None:
            vector = self._embedder.embed(topic)
            self._vectors[key] = vector
            while len(self._vectors) > VECTOR_CACHE:
                self._vectors.popitem(last=False)
        else:
            self._vectors.move_to_end(key)
        return vector

    def matches(
        self,
        topic: str,
        threshold: float,
        types: Iterable[NodeType],
        *,
        after: str,
        until: str,
        hidden: Callable[[Node], bool],
        unseen: frozenset[NodeType] = frozenset(),
    ) -> list[TopicMatch]:
        wanted = [t for t in types if t not in unseen]
        if not wanted:
            return []
        # Each index scores in its own way (a distance in memory, OpenSearch's cosinesimil score): it says how its
        # score reads as a cosine, and one that cannot say has no threshold to hold to.
        to_cosine = getattr(self._index, "cosine", None)
        if to_cosine is None:
            return []
        # The window goes into the search, so the nearest records are the new ones: filtered afterwards, the
        # nearest records of all time would crowd out a new one (code review 4ff7d95d #2).
        filters = {**(HybridSearch.build_filters(wanted, None) or {}), "updated_at": {"$gt": after}}
        hits = self._index.query(self._vector(topic), CANDIDATES, filters)
        scored: dict[str, float] = {}
        for hit in hits:
            similarity = float(to_cosine(hit.distance))
            if similarity >= threshold and hit.key not in scored:
                scored[hit.key] = similarity
        nodes = self._graph.get_many(list(scored))
        out = [
            TopicMatch(n, scored[n.id])
            for n in nodes.values()
            if after < n.updated_at <= until and n.type in wanted and not hidden(n)
        ]
        return sorted(out, key=lambda m: (m.node.updated_at, m.similarity), reverse=True)


def _match_row(m: TopicMatch, reason: str | None = None) -> dict[str, Any]:
    n = m.node
    row: dict[str, Any] = {
        "id": n.id,
        "type": n.type.value,
        "title": n.title,
        "summary": n.summary[:300],
        "evidence_url": n.evidence_url,
        "updated_at": n.updated_at,
        "similarity": round(m.similarity, 3),
    }
    if reason:
        row["reason"] = reason
    return row


def topic_section(
    watches: Iterable[TopicWatch],
    matcher: TopicMatcher,
    *,
    hidden: Callable[[Node], bool],
    unseen: frozenset[NodeType] = frozenset(),
    judge: TopicJudge | None = None,
    subject: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    remaining: Callable[[], float] | None = None,
) -> Callable[[str, str], list[dict[str, Any]]]:
    """The digest's ``topics`` callback: each topic watch with its new matches in the window.

    Without a judge (the in-app digest) the matches are layer 1, the records near the topic, and say
    ``judged: false``. With one (a delivered digest) the judge keeps those that are about the topic; when it gives
    no verdict (budget spent, guardrail, an error) layer 1 is kept and the topic says ``judged: false``. A topic
    whose matching fails is listed with no records and ``error: true``: one topic never stops the digest."""

    def section(after: str, until: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        started = clock()
        for w in watches:
            entry: dict[str, Any] = {"topic": w.to_json(), "new": [], "count": 0, "judged": False}
            try:
                found = matcher.matches(
                    w.topic, w.threshold, w.types or TOPIC_TYPES, after=after, until=until, hidden=hidden, unseen=unseen
                )
            except Exception as err:  # one topic's failure is logged and shown, never fatal
                log.warning(json.dumps({"event": "topic_match_failed", "topic": w.id, "error": type(err).__name__}))
                out.append({**entry, "error": True})
                continue
            rows = [_match_row(m) for m in found]
            # Judging stops once JUDGE_SECONDS have gone, so the sender never runs out of time and is retried,
            # which would pay for every judge call again (code review 4ff7d95d #4); the rest keep layer 1.
            # ``remaining`` (seconds left before the sender's send reserve) also stops it when less than one judge
            # call's worst case is left, however late the topics section started (code review a98dfa5b N1,
            # b0a3d890 #1).
            in_time = clock() - started < JUDGE_SECONDS and (remaining is None or remaining() > JUDGE_CALL_SECONDS)
            if judge is not None and found and in_time:
                pool = found[:MAX_CANDIDATES]
                verdicts = judge.judge(
                    w.topic, [Candidate(m.node.id, m.node.title, m.node.summary) for m in pool], subject
                )
                if verdicts is not None:
                    kept = {v.id: v.reason for v in verdicts}
                    rows = [_match_row(m, kept[m.node.id]) for m in pool if m.node.id in kept]
                    entry["judged"] = True
                    # The judge sees the newest MAX_CANDIDATES; say how many it never saw (code review 4ff7d95d #8).
                    entry["unjudged"] = len(found) - len(pool)
            out.append({**entry, "new": rows[:PER_TOPIC], "count": len(rows)})
        return out

    return section


def topic_watches(ctx: Any, *, judged: bool = True) -> Callable[..., Callable[[str, str], list[dict[str, Any]]]] | None:
    """For a subscriber, the digest's ``topics`` callback over their topic watches; None when the context has no
    topic watches. ``judged`` uses the context's judge (None when it is switched off, and always in the API)."""
    store: TopicStore | None = getattr(ctx, "topics", None)
    if store is None:
        return None

    def for_subject(
        subject: str,
        *,
        hidden: Callable[[Node], bool],
        unseen: frozenset[NodeType] = frozenset(),
        charge: Callable[[], object] | None = None,
        remaining: Callable[[], float] | None = None,
    ) -> Callable[[str, str], list[dict[str, Any]]]:
        """``charge`` runs once when the reader has topics (the API's rate limit); when it refuses, each topic is
        listed with ``error: true`` and the rest of the digest goes on (code review a98dfa5b N2). ``remaining`` is the
        seconds left before the sender's send reserve."""
        judge = getattr(ctx, "topic_judge", None) if judged else None

        def section(after: str, until: str) -> list[dict[str, Any]]:
            # Two racing creates can both pass the count check and store one topic too many; a digest reads only
            # the oldest MAX_TOPICS, so the race never raises what one reader's digest may cost (code review
            # 4ff7d95d #15).
            watches = store.list(subject)[:MAX_TOPICS]
            if not watches:
                return []
            if charge is not None:
                try:
                    charge()
                except RateLimitedError:
                    # The reason lets the page hold Mark as read until the limit clears, so the refused window's
                    # matches are not skipped (code review b0a3d890 #2, #5).
                    log.info(json.dumps({"event": "topic_rate_limited", "topics": len(watches)}))
                    return [
                        {
                            "topic": w.to_json(),
                            "new": [],
                            "count": 0,
                            "judged": False,
                            "error": True,
                            "reason": "rate_limited",
                        }
                        for w in watches
                    ]
            return topic_section(
                watches,
                ctx.topic_matcher,
                hidden=hidden,
                unseen=unseen,
                judge=judge,
                subject=subject,
                remaining=remaining,
            )(after, until)

        return section

    return for_subject


class TopicStore:
    """A reader's topic watches: ``USER#<subject>`` / ``TOPIC#<id>`` rows in the operational table."""

    def __init__(self, table: Any, clock: Clock) -> None:
        self._t = table
        self._clock = clock

    def list(self, subject: str) -> list[TopicWatch]:
        rows = Query.all_items(
            self._t, KeyConditionExpression=Key("pk").eq(f"USER#{subject}") & Key("sk").begins_with("TOPIC#")
        )
        return sorted((_from_row(r) for r in rows), key=lambda w: w.at)

    def get(self, subject: str, tid: str) -> TopicWatch:
        item = self._t.get_item(Key={"pk": f"USER#{subject}", "sk": f"TOPIC#{tid}"}).get("Item")
        if item is None:
            raise NotFoundError("no such topic watch")
        return _from_row(item)

    def create(self, subject: str, body: Mapping[str, Any]) -> TopicWatch:
        topic, threshold, types, label = parse_topic(body)
        current = self.list(subject)
        if any(w.topic.casefold() == topic.casefold() for w in current):
            raise ValidationError("you already watch this topic")
        if len(current) >= MAX_TOPICS:
            raise ValidationError(f"at most {MAX_TOPICS} watched topics: remove one first")
        watch = TopicWatch(secrets.token_hex(8), topic, threshold, types, label, iso(self._clock.now()))
        self._t.put_item(Item=_to_row(subject, watch))
        return watch

    def update(self, subject: str, tid: str, body: Mapping[str, Any]) -> TopicWatch:
        _known(body, _KEYS, "topic watch")
        nulls = sorted(k for k, v in body.items() if v is None)
        if nulls:  # null neither keeps nor resets a field: say which (code review 4ff7d95d #14)
            raise ValidationError(f"{', '.join(nulls)}: leave a field out to keep it; null is not a value")
        old = self.get(subject, tid)
        merged = {
            "topic": body.get("topic", old.topic),
            "threshold": body.get("threshold", body.get("similarity_threshold", old.threshold)),
            "types": body.get("types", body.get("knowledge_types", [t.value for t in old.types])),
            "label": body.get("label", old.label),
        }
        topic, threshold, types, label = parse_topic(merged)
        if topic.casefold() != old.topic.casefold() and any(
            w.topic.casefold() == topic.casefold() for w in self.list(subject) if w.id != tid
        ):
            raise ValidationError("you already watch this topic")
        watch = TopicWatch(tid, topic, threshold, types, label, old.at)
        self._t.put_item(Item=_to_row(subject, watch))
        return watch

    def delete(self, subject: str, tid: str) -> None:
        self.get(subject, tid)
        self._t.delete_item(Key={"pk": f"USER#{subject}", "sk": f"TOPIC#{tid}"})


def parse_simulate(
    body: Mapping[str, Any], now: str, default_since: str
) -> tuple[str, float, tuple[NodeType, ...], str]:
    """A simulate request: a topic, threshold and types as for a watch, and ``since`` (ISO 8601, default a week
    back)."""
    _known(body, _SIMULATE_KEYS, "simulate")
    since = body.get("since")
    if since in (None, ""):
        after = default_since
    else:
        try:
            after = iso(parse_iso(str(since)))
        except ValueError as err:
            raise ValidationError("since must be an ISO 8601 time such as 2026-12-01T00:00:00Z") from err
        if after > now:
            raise ValidationError("since must not be in the future")
    return _topic(body.get("topic")), _threshold(body), _types(body), after


def _to_row(subject: str, w: TopicWatch) -> dict[str, Any]:
    return {
        "pk": f"USER#{subject}",
        "sk": f"TOPIC#{w.id}",
        "kind": "topic_watch",
        "topic": w.topic,
        "threshold": Decimal(str(w.threshold)),
        "types": [t.value for t in w.types],
        "label": w.label,
        "at": w.at,
    }


def _from_row(r: Mapping[str, Any]) -> TopicWatch:
    known = {t.value: t for t in TOPIC_TYPES}
    return TopicWatch(
        id=str(r["sk"]).removeprefix("TOPIC#"),
        topic=str(r["topic"]),
        threshold=float(r.get("threshold", DEFAULT_THRESHOLD)),
        types=tuple(known[v] for v in r.get("types", []) if v in known) or TOPIC_TYPES,
        label=str(r.get("label", "")),
        at=str(r.get("at", "")),
    )
