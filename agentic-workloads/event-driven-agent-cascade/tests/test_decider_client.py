# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import io
import json
from unittest.mock import MagicMock

import httpx
import pytest

from cascade.decider_client import DeciderClient, DeciderError

QUESTIONS = {
    "intent": {"type": "choice", "instructions": "?", "criteria": {"new_task": "", "none": ""}},
    "done_T1": {"type": "noul", "instructions": "?"},
}
RESPONSE = {
    "answers": {
        "intent": {"type": "choice", "choice": "new_task", "confidence": 0.95},
        "done_T1": {"type": "noul", "noul": 0.12},
    }
}


def test_http_transport_parses_answers(monkeypatch):
    def fake_post(url, json, timeout):
        assert url == "http://127.0.0.1:8000/v1/systemone"
        assert json["questions"] == QUESTIONS
        return httpx.Response(200, json=RESPONSE)

    monkeypatch.setattr(httpx, "post", fake_post)
    answer = DeciderClient().ask("state", QUESTIONS)
    assert answer.choice["intent"] == ("new_task", 0.95)
    assert answer.noul["done_T1"] == pytest.approx(0.12)


def test_http_error_raises(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(503, text="overloaded"))
    with pytest.raises(DeciderError, match="503"):
        DeciderClient().ask("state", QUESTIONS)


def test_unreachable_server_raises(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(DeciderError, match="refused"):
        DeciderClient().ask("state", QUESTIONS)


def test_missing_answer_raises(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, json={"answers": {}}))
    with pytest.raises(DeciderError, match="omitted"):
        DeciderClient().ask("state", QUESTIONS)


def test_sagemaker_transport(monkeypatch):
    client = DeciderClient(sagemaker_endpoint="decider-endpoint")
    fake = MagicMock()
    fake.invoke_endpoint.return_value = {"Body": io.BytesIO(json.dumps(RESPONSE).encode())}
    client._sagemaker = fake
    answer = client.ask("state", QUESTIONS)
    assert client.transport == "sagemaker"
    kwargs = fake.invoke_endpoint.call_args.kwargs
    assert kwargs["EndpointName"] == "decider-endpoint"
    assert json.loads(kwargs["Body"])["state"] == "state"
    assert answer.choice["intent"][0] == "new_task"
