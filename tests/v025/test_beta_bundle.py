"""Check what actually ships to participants, including lazy-loaded chunks."""

import os
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[2] / "web"
VITE = WEB / "node_modules/.bin/vite"


@pytest.fixture(scope="module")
def beta_bundle(tmp_path_factory):
    if not VITE.is_file():
        pytest.skip("Install web dependencies with npm --prefix web ci")
    output = tmp_path_factory.mktemp("beta-bundle")
    subprocess.run(
        [str(VITE), "build", "--outDir", str(output)],
        cwd=WEB,
        env={**os.environ, "VITE_BETA": "true"},
        check=True,
    )
    return output


def test_beta_bundle_omits_dev_credentials(beta_bundle):
    chunks = list(beta_bundle.rglob("*.js"))
    assert chunks
    for chunk in chunks:
        source = chunk.read_text()
        for preset in (
            "admin",
            "proposer",
            "auditor",
            "evidencer-1",
            "reviewer",
            "arbiter",
        ):
            if f"avgrs-{preset}-token" in source:
                pytest.fail(f"development preset in {chunk.name}")


def test_beta_entrypoint_is_self_contained(beta_bundle):
    html = (beta_bundle / "index.html").read_text()
    assert 'href="https://' not in html
    assert 'src="https://' not in html
    assert "<script>" not in html  # restrictive script-src 'self'
