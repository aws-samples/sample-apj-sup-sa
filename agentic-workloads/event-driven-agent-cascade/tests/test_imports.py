# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Every module imports, including those only used by Claude or in the cloud."""
import importlib

import pytest

MODULES = [
    "cascade", "cascade.router", "cascade.decider_client", "cascade.decider_questions",
    "accounts_payable.ap_system", "accounts_payable.ap_system_dynamodb", "accounts_payable.claude_tools",
    "accounts_payable.claude_agent", "cloud.lambda_router", "cloud.agentcore_claude_agent", "eval.compare",
]


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name):
    importlib.import_module(name)


def test_claude_tools_build():
    from accounts_payable.ap_system import InMemoryAPSystem
    from accounts_payable.claude_tools import make_tools

    assert len(make_tools(InMemoryAPSystem())) == 15
