"""The Dockerfile's Python matches the project's (Trac /trac_mcp_server #284).

CI, the local ``.venv`` and the deploy pins all run the Python in
``.python-version``; the image is the one environment that named a looser
tag (``python:3.12-slim``) and so drifted to whatever 3.12.x was newest.
"""

import re
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def test_every_base_image_is_the_project_python_slim():
    want = (REPO / ".python-version").read_text().strip() + "-slim"
    tags = re.findall(
        r"^FROM\s+python:(\S+)", (REPO / "Dockerfile").read_text(), re.M
    )
    assert len(tags) >= 2, (
        f"expected a build and a runtime stage: {tags}"
    )
    assert tags == [want] * len(tags)


@pytest.mark.parametrize(
    "port, want", [(None, "8080"), ("", "8080"), ("9000", "9000")]
)
def test_healthcheck_asks_the_configured_port(monkeypatch, port, want):
    code = re.search(
        r'^\s*CMD python -c "(.*)"$',
        (REPO / "Dockerfile").read_text(),
        re.M,
    )
    assert code, "no python -c health check"
    if port is None:
        monkeypatch.delenv("TRAC_MCP_PORT", raising=False)
    else:
        monkeypatch.setenv("TRAC_MCP_PORT", port)
    urls: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", urls.append)
    exec(code.group(1), {})
    assert urls == [f"http://localhost:{want}/healthz"]
