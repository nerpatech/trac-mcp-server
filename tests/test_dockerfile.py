"""The Dockerfile's Python matches the project's (Trac /trac_mcp_server #284).

CI, the local ``.venv`` and the deploy pins all run the Python in
``.python-version``; the image is the one environment that named a looser
tag (``python:3.12-slim``) and so drifted to whatever 3.12.x was newest.
"""

import re
from pathlib import Path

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
