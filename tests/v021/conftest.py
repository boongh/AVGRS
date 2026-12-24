from contextlib import ExitStack

import pytest
from starlette.testclient import TestClient

from ._swarm import Swarm


@pytest.fixture
def swarm(tmp_path):
    """Construct isolated swarms on demand so missing policies fail inside tests."""
    with ExitStack() as stack:

        def build(*, mcp=False, assigned=False, **reputation):
            s = Swarm(tmp_path, stack, mcp, assigned, reputation)
            s.client = stack.enter_context(
                TestClient(s.app, base_url="http://localhost:8000")
            )
            return s

        yield build
