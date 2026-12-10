# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The search index creator (inline Lambda code): it waits out the access policy's propagation."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from typing import Any, Self

import pytest

from insights_radar_infra import search


@pytest.fixture
def handler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    sent: list[tuple[str, dict[str, Any], str]] = []
    cfn: Any = types.ModuleType("cfnresponse")
    cfn.SUCCESS, cfn.FAILED = "SUCCESS", "FAILED"
    cfn.send = lambda _e, _c, status, data, physical: sent.append(
        (status, data, physical)
    )
    stubs: dict[str, Any] = {
        n: types.ModuleType(n)
        for n in ("boto3", "botocore", "botocore.auth", "botocore.awsrequest")
    }
    stubs["botocore.auth"].SigV4Auth = object
    stubs["botocore.awsrequest"].AWSRequest = object
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setitem(sys.modules, "cfnresponse", cfn)
    # Load the inline code the way Lambda does: as a module file.
    source = tmp_path / "index.py"
    source.write_text(search._INDEX_HANDLER)
    spec = importlib.util.spec_from_file_location("index_handler", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ns: dict[str, Any] = module.__dict__
    ns["sent"] = sent
    return ns


def _event(kind: str = "Create") -> dict[str, Any]:
    return {
        "RequestType": kind,
        "ResourceProperties": {
            "Endpoint": "https://c.aoss",
            "Indexes": '{"nodes": {}, "knowledge": {}}',
        },
    }


def test_a_403_while_the_policy_propagates_is_retried(handler: dict[str, Any]) -> None:
    answers = iter(
        [403, 403, 404, 200, 404, 201]
    )  # nodes: refused twice, then missing, made; knowledge
    calls: list[tuple[str, str]] = []

    def call(m: str, u: str, b: bytes | None = None) -> int:
        calls.append((m, u))
        return next(answers)

    handler["_call"] = call
    naps: list[float] = []
    handler["time"] = types.SimpleNamespace(monotonic=lambda: 0.0, sleep=naps.append)
    handler["on_event"](_event(), None)
    assert handler["sent"] == [("SUCCESS", {}, "https://c.aoss")]
    # Two waits for the access policy, then one settle so Bedrock can see the new indexes.
    assert calls[-1] == ("PUT", "https://c.aoss/knowledge") and naps == [15, 15, 60]


def test_a_403_that_outlasts_the_wait_fails_the_deploy(handler: dict[str, Any]) -> None:
    handler["_call"] = lambda m, u, b=None: 403
    handler["WAIT"] = 0
    handler["on_event"](_event(), None)
    assert handler["sent"] == [
        ("FAILED", {"Error": "create index nodes: HTTP 403"}, "indexes")
    ]


def test_an_existing_index_is_kept_and_a_delete_touches_nothing(
    handler: dict[str, Any],
) -> None:
    calls: list[str] = []

    def call(m: str, u: str, b: bytes | None = None) -> int:
        calls.append(m)
        return 200

    handler["_call"] = call
    naps: list[float] = []
    handler["time"] = types.SimpleNamespace(monotonic=lambda: 0.0, sleep=naps.append)
    handler["on_event"](_event("Update"), None)
    handler["on_event"](
        {**_event("Delete"), "PhysicalResourceId": "https://c.aoss"}, None
    )
    assert calls == ["HEAD", "HEAD"]
    assert naps == []  # nothing new, so no settle wait
    assert [s[0] for s in handler["sent"]] == ["SUCCESS", "SUCCESS"]


def test_every_signed_request_carries_the_payload_hash(
    handler: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without X-Amz-Content-SHA256 OpenSearch Serverless answers 403 to a correctly signed request.
    import hashlib
    import urllib.request

    signed: list[dict[str, str]] = []

    class Request:
        def __init__(
            self, method: str, url: str, data: bytes | None, headers: dict[str, str]
        ) -> None:
            self.headers = dict(headers)
            signed.append(self.headers)

    class Signer:
        def __init__(self, *_: Any) -> None:
            pass

        def add_auth(self, req: Request) -> None:
            req.headers["Authorization"] = "AWS4-HMAC-SHA256 test"

    class Reply:
        status = 200

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    sent: list[dict[str, str]] = []
    monkeypatch.setenv("AWS_REGION", "us-east-1")

    def urlopen(r: Any, timeout: int) -> Reply:
        sent.append(dict(r.headers))
        return Reply()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    handler["AWSRequest"], handler["SigV4Auth"] = Request, Signer
    handler["boto3"] = types.SimpleNamespace(
        Session=lambda: types.SimpleNamespace(get_credentials=lambda: None)
    )
    assert handler["_call"]("PUT", "https://c.aoss/nodes", b'{"a": 1}') == 200
    assert handler["_call"]("HEAD", "https://c.aoss/nodes") == 200
    assert signed[0]["X-Amz-Content-SHA256"] == hashlib.sha256(b'{"a": 1}').hexdigest()
    assert signed[1]["X-Amz-Content-SHA256"] == hashlib.sha256(b"").hexdigest()
    assert all("Authorization" in h for h in sent) and len(sent) == 2


def test_a_changed_mapping_is_added_to_an_existing_index(
    handler: dict[str, Any],
) -> None:
    """Code review 4c23187 #6: an index that existed was skipped, so a new field never reached it."""
    calls: list[tuple[str, str, bytes | None]] = []
    answers = iter([200, 200, 200])

    def call(m: str, u: str, b: bytes | None = None) -> int:
        calls.append((m, u, b))
        return next(answers)

    handler["_call"] = call
    handler["time"] = types.SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda s: None)
    new = '{"nodes": {"mappings": {"properties": {"indexed_at": {"type": "long"}}}}, "knowledge": {}}'
    event = {
        "RequestType": "Update",
        "ResourceProperties": {"Endpoint": "https://c.aoss", "Indexes": new},
        "OldResourceProperties": {
            "Endpoint": "https://c.aoss",
            "Indexes": '{"nodes": {}, "knowledge": {}}',
        },
    }
    handler["on_event"](event, None)
    assert handler["sent"] == [("SUCCESS", {}, "https://c.aoss")]
    assert [(m, u) for m, u, _ in calls] == [
        ("HEAD", "https://c.aoss/nodes"),
        ("PUT", "https://c.aoss/nodes/_mapping"),
        ("HEAD", "https://c.aoss/knowledge"),
    ]
    assert calls[1][2] == b'{"properties": {"indexed_at": {"type": "long"}}}'
    handler["_call"] = lambda m, u, b=None: 200 if m == "HEAD" else 400
    handler["sent"].clear()
    handler["on_event"](event, None)
    assert handler["sent"] == [
        ("FAILED", {"Error": "update the mapping of index nodes: HTTP 400"}, "indexes")
    ]


def test_changed_settings_are_logged_and_never_fail_the_deploy(
    handler: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """Code review 8265409 #5, 7605021 #1: a settings change is not applied to a live index, and is said so in
    the log. Failing it instead left a rollback (old and new swapped) failing the same way."""
    handler["_call"] = lambda m, u, b=None: 200
    handler["time"] = types.SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda s: None)
    new, old = '{"nodes": {"settings": {"index": {"knn": true}}}}', '{"nodes": {}}'
    for props, previous in ((new, old), (old, new)):  # the update, then its rollback
        event = {
            "RequestType": "Update",
            "ResourceProperties": {"Endpoint": "https://c.aoss", "Indexes": props},
            "OldResourceProperties": {
                "Endpoint": "https://c.aoss",
                "Indexes": previous,
            },
        }
        handler["on_event"](event, None)
    assert [s[0] for s in handler["sent"]] == ["SUCCESS", "SUCCESS"]
    assert capsys.readouterr().out.count("index settings changed") == 2
