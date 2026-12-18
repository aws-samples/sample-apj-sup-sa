# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Each vector index turns its own hit score back into the cosine similarity (code review c7ab7a93 M2)."""

from __future__ import annotations

import math

import pytest

from insights_radar.graph.opensearch import OpenSearchIndex
from insights_radar.graph.search import InMemoryVectorIndex


@pytest.mark.parametrize("cosine", [1.0, 0.5, 0.0, -0.5, -1.0])
def test_opensearch_cosinesimil_score_is_turned_back_into_cosine(cosine: float) -> None:
    # cosinesimil approximate k-NN scores (2 - d) / 2 with d = 1 - cosine.
    score = (2.0 - (1.0 - cosine)) / 2.0
    assert math.isclose(OpenSearchIndex.cosine(score), cosine)


@pytest.mark.parametrize("cosine", [1.0, 0.5, 0.0, -1.0])
def test_in_memory_distance_is_turned_back_into_cosine(cosine: float) -> None:
    assert math.isclose(InMemoryVectorIndex.cosine(1.0 - cosine), cosine)
