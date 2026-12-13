# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""openCypher on Amazon Neptune: one query is one transaction.

``NeptuneCypher`` signs each query with the function's role (IAM database authentication) through
the ``neptunedata`` API. Writers that touch the same vertex at the same moment make Neptune cancel
one of them with ``ConcurrentModificationException``; those are retried with jittered backoff, and if
they persist the caller gets a 409 it can retry, never a 500 (the internal radar's write-retry).

A second ``CREATE`` of a vertex or relationship with an id that already exists fails with a
constraint violation. That is how the graph keeps names and idempotency keys unique, so it surfaces
as ``DuplicateId`` for the repository to handle.

Tests swap in any object with the same ``run`` method (``CypherClient``).
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable
from typing import Any, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, CredentialRetrievalError, HTTPClientError
from botocore.exceptions import ConnectionError as BotoConnectionError

from insights_radar.core.errors import ConcurrentWriteError, GraphTooBigError, ServiceUnavailableError

ATTEMPTS = 6
_RETRYABLE = frozenset(
    {
        "ConcurrentModificationException",
        "ThrottlingException",
        "TooManyRequestsException",
    }
)
# The same query runs out of memory again: not retried, and not reported as a write conflict (code review bf98684 #6).
_TOO_BIG = frozenset({"MemoryLimitExceededException"})
_UNAVAILABLE = frozenset({"ServiceUnavailableException", "TimeLimitExceededException"})
_DUPLICATE = frozenset({"ConstraintViolationException"})
# A taken vertex or edge id may also come back as a bad request naming the id; any other error that happens to
# say "already exists" is not a duplicate and must surface as itself (code review 3286fc3 #4).
_TAKEN_ID = re.compile(r"\bid\b.*\balready exists\b|\balready exists\b.*\bid\b", re.IGNORECASE | re.DOTALL)


def _is_duplicate(code: str, message: str) -> bool:
    return code in _DUPLICATE or (code == "BadRequestException" and bool(_TAKEN_ID.search(message)))


class DuplicateId(Exception):
    """A CREATE named an id that is already taken (the unique-key check)."""


class CypherClient(Protocol):
    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]: ...


class NeptuneCypher:
    def __init__(
        self,
        endpoint: str,
        port: str | int = 8182,
        client: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if client is None:
            client = boto3.client(
                "neptunedata",
                endpoint_url=f"https://{endpoint}:{port}",
                config=Config(retries={"max_attempts": 1, "mode": "standard"}, read_timeout=30),
            )
        self._client = client
        self._sleep = sleep

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        attempt = 0
        while True:
            try:
                kwargs: dict[str, Any] = {"openCypherQuery": query}
                if params:
                    kwargs["parameters"] = json.dumps(params)
                res = self._client.execute_open_cypher_query(**kwargs)
                rows: Any = res.get("results") or []
                return [dict(r) for r in rows]
            except ClientError as err:
                code = err.response.get("Error", {}).get("Code", "")
                message = str(err.response.get("Error", {}).get("Message", ""))
                if _is_duplicate(code, message):
                    raise DuplicateId(message) from err
                if code in _TOO_BIG:
                    raise GraphTooBigError("the graph ran out of memory for this request; narrow it") from err
                if code in _UNAVAILABLE:
                    raise ServiceUnavailableError("the graph is busy; retry") from err
                if code not in _RETRYABLE:
                    raise
                attempt += 1
                if attempt >= ATTEMPTS:
                    if code != "ConcurrentModificationException":
                        # Throttling is capacity, not a write conflict: a 503, so reads are not told of conflicts
                        # (code review 92b0ff4 #2).
                        raise ServiceUnavailableError("the graph is throttling requests; retry") from err
                    raise ConcurrentWriteError("the graph is busy with concurrent writes; retry") from err
                self._sleep(min(2.0, 0.05 * 2**attempt) * (0.5 + secrets.randbelow(1000) / 1000))
            except CredentialRetrievalError as err:
                # The role's credentials could not be refreshed: a passing STS fault on Lambda, so the caller
                # may retry (code review 7e7011f #5). Nothing was sent, so nothing can have committed.
                raise ServiceUnavailableError("the graph's credentials could not be refreshed; retry") from err
            except (BotoConnectionError, HTTPClientError) as err:
                # A connection or read timeout: the caller gets a retryable 503, not a 500. Not retried here,
                # since a write that timed out may still have committed (code review 3286fc3 #5). Other botocore
                # errors (a rejected parameter, no credentials) are faults, not outages, and are not dressed up
                # as one (code review 4447855 #3).
                raise ServiceUnavailableError("the graph did not answer in time; retry") from err
