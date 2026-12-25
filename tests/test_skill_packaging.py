"""A build carries the skill's files (Trac /trac_mcp_server #340).

``build_py`` of a copy of the project, so the answer comes from
``pyproject.toml`` and nothing is left in the checkout.
"""

import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SKILLS = Path("trac_mcp_server") / "skills"


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_build_py_ships_the_skill_files(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", "setup.py", "README.md", "LICENSE"):
        shutil.copy(REPO / name, project / name)
    shutil.copytree(
        REPO / "src",
        project / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
    )
    out = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, "setup.py", "-q", "build_py", "-d", str(out)],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(_files(out / SKILLS)) == [
        "trac-tickets/SKILL.md",
        "trac-tickets/references/tracwiki-syntax.md",
    ]
    assert _files(out / SKILLS) == _files(REPO / "src" / SKILLS)
