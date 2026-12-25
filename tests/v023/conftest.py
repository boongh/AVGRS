"""Shared pytest fixtures for the v0.2.3 (§13) contract suite."""

from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient

from ._swarm import Swarm


@pytest.fixture
def swarm(tmp_path):
    with ExitStack() as stack:

        def make(
            *,
            assigned=False,
            mcp=False,
            workers=None,
            scheduler=None,
            deterministic_verifiers=None,
            **reputation,
        ):
            s = Swarm(
                tmp_path,
                stack,
                mcp=mcp,
                assigned=assigned,
                reputation=reputation,
                workers=workers,
                scheduler=scheduler,
                deterministic_verifiers=deterministic_verifiers,
            )
            s.client = stack.enter_context(TestClient(s.app))
            return s

        yield make
