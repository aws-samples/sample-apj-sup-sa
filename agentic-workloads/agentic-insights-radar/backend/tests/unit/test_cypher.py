# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""NeptuneCypher: what reaches Neptune, and what each of its errors becomes."""

from __future__ import annotations

import json
from typing import Any

import pytest
from botocore.exceptions import ClientError

from insights_radar.core.errors import ConflictError, GraphTooBigError, ServiceUnavailableError
from insights_radar.graph.cypher import ATTEMPTS, DuplicateId, NeptuneCypher


def _error(code: str, message: str = "x") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "ExecuteOpenCypherQuery")


class _Neptune:
    def __init__(self, failures: list[ClientError] | None = None, results: Any = None) -> None:
        self.failures = failures or []
        self.results = results if results is not None else [{"a": 1}]
        self.calls: list[dict[str, Any]] = []

    def execute_open_cypher_query(self, **kw: Any) -> dict[str, Any]:
        self.calls.append(kw)
        if self.failures:
            raise self.failures.pop(0)
        return {"results": self.results}


def test_a_query_and_its_parameters_go_as_json() -> None:
    fake = _Neptune()
    rows = NeptuneCypher("db.example", client=fake).run("RETURN $x AS a", {"x": 1})
    assert rows == [{"a": 1}] and json.loads(fake.calls[0]["parameters"]) == {"x": 1}
    NeptuneCypher("db.example", client=fake).run("RETURN 1")
    assert "parameters" not in fake.calls[1]
    assert NeptuneCypher("db.example", client=_Neptune(results=[])).run("RETURN 1") == []


def test_throttling_that_outlasts_the_retries_is_a_503_not_a_conflict() -> None:
    # Code review 92b0ff4 #2.
    for code in ("ThrottlingException", "TooManyRequestsException"):
        stuck = _Neptune([_error(code)] * ATTEMPTS)
        with pytest.raises(ServiceUnavailableError, match="throttling"):
            NeptuneCypher("db.example", client=stuck, sleep=lambda s: None).run("RETURN 1")
        assert len(stuck.calls) == ATTEMPTS


def test_concurrent_writes_are_retried_then_become_409() -> None:
    sleeps: list[float] = []
    fake = _Neptune([_error("ConcurrentModificationException"), _error("ThrottlingException")])
    assert NeptuneCypher("db.example", client=fake, sleep=sleeps.append).run("RETURN 1") == [{"a": 1}]
    assert len(sleeps) == 2 and all(0 < s <= 3.0 for s in sleeps)
    stuck = _Neptune([_error("ConcurrentModificationException")] * ATTEMPTS)
    with pytest.raises(ConflictError, match="busy"):
        NeptuneCypher("db.example", client=stuck, sleep=lambda s: None).run("RETURN 1")
    assert len(stuck.calls) == ATTEMPTS


@pytest.mark.parametrize(
    ("code", "message", "raised"),
    [
        ("ConstraintViolationException", "x", DuplicateId),
        ("BadRequestException", "Vertex with id already exists: K#x", DuplicateId),
        # Code review 3286fc3 #4: only a taken id is a duplicate, not any error that says "already exists".
        ("BadRequestException", "A parameter named rows already exists", ClientError),
        ("InvalidParameterException", "Vertex with id already exists: K#x", ClientError),
        ("ServiceUnavailableException", "x", ServiceUnavailableError),
        ("TimeLimitExceededException", "x", ServiceUnavailableError),
        # Code review bf98684 #6: the same query runs out of memory again, and it is no write conflict.
        ("MemoryLimitExceededException", "x", GraphTooBigError),
        ("MalformedQueryException", "x", ClientError),
        ("AccessDeniedException", "x", ClientError),
    ],
)
def test_errors_map_to_what_the_caller_can_act_on(code: str, message: str, raised: type[Exception]) -> None:
    fake = _Neptune([_error(code, message)])
    with pytest.raises(raised):
        NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("RETURN 1")
    assert len(fake.calls) == 1  # never retried


def test_an_out_of_memory_query_is_not_retried_by_the_client() -> None:
    # Code review a30a66e #3: Retry-After 1 had a client rerun the query that just ran out of memory.
    from insights_radar.api.http import error_response

    fake = _Neptune([_error("MemoryLimitExceededException", "x")])
    with pytest.raises(GraphTooBigError) as err:
        NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("RETURN 1")
    assert "Retry-After" not in error_response(err.value).headers


def test_the_default_client_targets_the_cluster_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import insights_radar.graph.cypher as cypher

    seen: dict[str, Any] = {}

    def client(name: str, **kw: Any) -> Any:
        seen.update(name=name, **kw)
        return _Neptune()

    monkeypatch.setattr(cypher.boto3, "client", client)
    NeptuneCypher("db.example", 8182).run("RETURN 1")
    assert seen["name"] == "neptunedata" and seen["endpoint_url"] == "https://db.example:8182"


def test_a_connection_or_read_timeout_is_a_retryable_503_and_is_not_retried() -> None:
    # Code review 3286fc3 #5: botocore transport errors are not ClientError, so they reached the API as a 500.
    from botocore.exceptions import EndpointConnectionError, ReadTimeoutError

    for err in (ReadTimeoutError(endpoint_url="https://db.example"), EndpointConnectionError(endpoint_url="x")):
        fake = _Neptune([err])  # type: ignore[list-item]
        with pytest.raises(ServiceUnavailableError, match="did not answer"):
            NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("CREATE (n)")
        assert len(fake.calls) == 1  # a write that timed out may have committed: never sent again


def test_a_botocore_fault_that_is_no_timeout_is_not_reported_as_one() -> None:
    # Code review 4447855 #3: a rejected parameter or missing credentials became a retryable 503.
    from botocore.exceptions import ConnectTimeoutError, NoCredentialsError, ParamValidationError

    for err in (NoCredentialsError(), ParamValidationError(report="bad")):
        fake = _Neptune([err])  # type: ignore[list-item]
        with pytest.raises(type(err)):
            NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("RETURN 1")
    fake = _Neptune([ConnectTimeoutError(endpoint_url="https://db.example")])  # type: ignore[list-item]
    with pytest.raises(ServiceUnavailableError, match="did not answer"):
        NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("RETURN 1")


def test_a_failed_credential_refresh_is_a_retryable_503() -> None:
    # Code review 7e7011f #5: a passing STS fault on Lambda must not become a bare 500.
    from botocore.exceptions import CredentialRetrievalError

    fake = _Neptune([CredentialRetrievalError(provider="container-role", error_msg="timed out")])  # type: ignore[list-item]
    with pytest.raises(ServiceUnavailableError, match="credentials could not be refreshed"):
        NeptuneCypher("db.example", client=fake, sleep=lambda s: None).run("RETURN 1")
    assert len(fake.calls) == 1
