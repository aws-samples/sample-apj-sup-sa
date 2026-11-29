# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Client for the Strands Decider System One API (``POST /v1/systemone``).

Two transports, one request format:
  * local HTTP   - ``strands-decider serve ... --host 127.0.0.1 --port 8000``
  * Amazon SageMaker AI - a real-time endpoint running the Decider container (IAM-signed InvokeEndpoint)

Configure with ``DECIDER_URL`` or ``DECIDER_SAGEMAKER_ENDPOINT``.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

from . import aws

DEFAULT_URL = "http://127.0.0.1:8000/v1/systemone"


class DeciderError(RuntimeError):
    """Raised when Decider cannot be reached or returns an unusable answer."""


@dataclass
class DeciderAnswer:
    """Parsed answers. ``noul`` values are P(true); ``choice`` values are (choice, confidence)."""

    noul: dict[str, float]
    choice: dict[str, tuple[str, float]]
    latency_ms: float
    raw: dict[str, Any]


class DeciderClient:
    """Sends questions to Strands Decider and parses the typed answers.

    Uses the SageMaker endpoint if one is configured (cloud mode), otherwise the local HTTP server.
    Calls are synchronous; one call can carry up to 64 questions about the same state.
    """

    def __init__(
        self,
        url: str | None = None,
        sagemaker_endpoint: str | None = None,
        region: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.sagemaker_endpoint = sagemaker_endpoint or os.environ.get("DECIDER_SAGEMAKER_ENDPOINT")
        self.url = url or os.environ.get("DECIDER_URL", DEFAULT_URL)
        self.region = region or aws.region()
        self.timeout_s = timeout_s
        self._sagemaker = None

    @property
    def transport(self) -> str:
        """Where requests go: "sagemaker" (cloud) or "http" (local server)."""
        return "sagemaker" if self.sagemaker_endpoint else "http"

    def ask(self, state: str, questions: dict[str, dict]) -> DeciderAnswer:
        """Ask several typed questions about one state in a single call.

        Raises DeciderError on any failure (unreachable, HTTP error, missing answer), so the router can
        escalate to Claude instead of acting on a guess.
        """
        body = {"state": state, "questions": questions}
        start = time.perf_counter()
        try:
            raw = self._invoke(body)
        except DeciderError:
            raise
        except Exception as exc:  # network, auth, throttling
            raise DeciderError(f"Decider call failed ({self.transport}): {exc!r}") from exc
        latency_ms = (time.perf_counter() - start) * 1000
        return self._parse(raw, questions, latency_ms)

    def _invoke(self, body: dict) -> dict:
        """Send the request. The body is identical for both transports: the Decider System One format."""
        if self.sagemaker_endpoint:
            # The client is created on first use, so local mode never needs AWS credentials here.
            if self._sagemaker is None:
                self._sagemaker = aws.client("sagemaker-runtime", region_name=self.region)
            response = self._sagemaker.invoke_endpoint(
                EndpointName=self.sagemaker_endpoint,
                ContentType="application/json",
                Accept="application/json",
                Body=json.dumps(body).encode(),
            )
            return json.loads(response["Body"].read())
        response = httpx.post(self.url, json=body, timeout=self.timeout_s)
        if response.status_code != 200:
            raise DeciderError(f"Decider returned HTTP {response.status_code}: {response.text[:300]}")
        return response.json()

    @staticmethod
    def _parse(raw: dict, questions: dict[str, dict], latency_ms: float) -> DeciderAnswer:
        """Check every question was answered and split answers by type (yes/no vs choice)."""
        answers = raw.get("answers")
        if not isinstance(answers, dict):
            raise DeciderError(f"Decider response has no answers: {str(raw)[:300]}")
        noul: dict[str, float] = {}
        choice: dict[str, tuple[str, float]] = {}
        for qid, question in questions.items():
            answer = answers.get(qid)
            if answer is None:
                raise DeciderError(f"Decider omitted an answer for {qid!r}")
            if question["type"] == "noul":
                noul[qid] = float(answer["noul"])
            elif question["type"] == "choice":
                choice[qid] = (str(answer["choice"]), float(answer.get("confidence", 0.0)))
        return DeciderAnswer(noul=noul, choice=choice, latency_ms=latency_ms, raw=raw)
