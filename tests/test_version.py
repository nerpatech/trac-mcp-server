"""
Tests for version module.

Covers the __version__ attribute, its single source in pyproject.toml,
the build-commit stamp and the version strings.
"""

import importlib.metadata
import re
import shutil
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest
import tomllib

import trac_mcp_server
from trac_mcp_server.version import (
    cli_version,
    format_cli_version,
    format_server_version,
    release_sha,
)


class TestVersionAttribute:
    """Test __version__ is properly set."""

    def test_version_exists(self):
        """__version__ is a non-empty string."""
        assert hasattr(trac_mcp_server, "__version__")
        assert isinstance(trac_mcp_server.__version__, str)
        assert len(trac_mcp_server.__version__) > 0

    def test_version_format(self):
        """__version__ matches semver pattern (X.Y.Z)."""
        version = trac_mcp_server.__version__
        assert re.match(r"^\d+\.\d+\.\d+$", version), (
            f"Version '{version}' does not match X.Y.Z pattern"
        )


REPO = Path(__file__).resolve().parent.parent


#: What a wheel build prints when the interpreter lacks a build tool,
#: not when the project is broken.
_MISSING_BUILD_TOOL = (
    "BackendUnavailable",
    "No module named pip",
    "No module named 'setuptools'",
    "Cannot import 'setuptools.build_meta'",
    "No matching distribution found",
)


def _setuptools_floor():
    """The ``setuptools>=X`` floor in pyproject's ``[build-system]``
    ``requires``, as a version, or None when it names none."""
    try:
        from packaging.version import Version
    except ImportError:  # not a declared dependency: skip the check
        return None

    requires = tomllib.loads((REPO / "pyproject.toml").read_text())[
        "build-system"
    ]["requires"]
    for req in requires:
        match = re.match(r"setuptools\s*>=\s*([0-9][^,;\s]*)", req)
        if match:
            return Version(match.group(1))
    return None


def _setuptools_version():
    try:
        from packaging.version import Version
    except ImportError:
        return None

    try:
        return Version(importlib.metadata.version("setuptools"))
    except importlib.metadata.PackageNotFoundError:
        return None


def _build_wheel(tmp_path, attr="trac_mcp_server.__version__"):
    """Build this project into a wheel from a copy in ``tmp_path`` (so
    parallel runs never share ``build/`` or ``*.egg-info``) and return
    the wheel path. ``attr`` is what the copy's ``[tool.setuptools.
    dynamic]`` version points at."""
    root = tmp_path / "project"
    root.mkdir()
    shutil.copytree(
        REPO / "src",
        root / "src",
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.egg-info", "_release.py"
        ),
    )
    for name in ("pyproject.toml", "setup.py", "README.md", "LICENSE"):
        shutil.copy(REPO / name, root / name)
    if attr != "trac_mcp_server.__version__":
        manifest = root / "pyproject.toml"
        manifest.write_text(
            manifest.read_text().replace(
                "trac_mcp_server.__version__", attr
            )
        )
    # --no-build-isolation does not enforce the [build-system] floor, and
    # an older setuptools rejects the PEP 639 license fields with an
    # error no marker below names: skip with the reason instead
    floor = _setuptools_floor()
    have = _setuptools_version()
    if floor is not None and have is not None and have < floor:
        pytest.skip(
            f"installed setuptools {have} is older than the "
            f"[build-system] floor {floor} in pyproject.toml"
        )
    wheels = tmp_path / "whl"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "-q",
            "--no-deps",
            "--no-build-isolation",
            "--disable-pip-version-check",
            "--no-index",
            "-w",
            str(wheels),
            str(root),
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0:
        if any(marker in output for marker in _MISSING_BUILD_TOOL):
            pytest.skip(
                "cannot build a wheel offline, a build dependency is "
                f"missing: {output.strip()[-300:]}"
            )
        pytest.fail(f"wheel build failed:\n{output}")
    (wheel,) = wheels.glob("trac_mcp_server-*.whl")
    return wheel


def _copied_version(tmp_path):
    """``__version__`` as written in the build copy's ``__init__.py``."""
    text = (
        tmp_path / "project/src/trac_mcp_server/__init__.py"
    ).read_text()
    return re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M).group(
        1
    )


def test_built_wheel_metadata_version_is_dunder_version(tmp_path):
    """The built wheel's METADATA ``Version:`` is the ``__version__``
    written in the copied source: pyproject.toml reads it through
    ``[tool.setuptools.dynamic]``. A real ``pip wheel`` build, no mocks
    (``Rules/testing/RealSubstrateNotMocks``; Trac /trac_mcp_server
    #255)."""
    wheel = _build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as zf:
        (name,) = [
            n
            for n in zf.namelist()
            if n.endswith(".dist-info/METADATA")
        ]
        metadata = zf.read(name).decode()
    match = re.search(r"^Version: (.+)$", metadata, re.M)
    assert match, metadata[:300]
    assert match.group(1) == _copied_version(tmp_path)
    assert match.group(1) == trac_mcp_server.__version__


def test_pyproject_does_not_write_the_version():
    """``[project]`` carries no ``version`` literal and lists it as
    dynamic, so ``__version__`` is the only place it is written (Trac
    /trac_mcp_server #255)."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text())[
        "project"
    ]
    assert "version" not in project
    assert "version" in project["dynamic"]


class TestReleaseSha:
    """release_sha() reads the stamp setup.py writes at build time
    (Trac /trac_mcp_server #170)."""

    def test_none_when_the_build_wrote_no_stamp(self, monkeypatch):
        # a None entry makes the import raise ImportError, as a
        # checkout with no _release.py does
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", None
        )
        assert release_sha() is None

    def test_the_stamped_value_when_there_is_one(self, monkeypatch):
        fake = types.ModuleType("trac_mcp_server._release")
        fake.RELEASE_SHA = "a" * 40
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", fake
        )
        assert release_sha() == "a" * 40

    def test_a_dirty_stamp_is_returned_as_written(self, monkeypatch):
        fake = types.ModuleType("trac_mcp_server._release")
        fake.RELEASE_SHA = "a" * 40 + "-dirty"
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", fake
        )
        assert release_sha() == "a" * 40 + "-dirty"

    @pytest.mark.parametrize(
        "value", ["unknown", "0123456789ab", "", "a" * 40 + "-dirt"]
    )
    def test_a_value_that_is_not_a_sha_is_none(
        self, monkeypatch, value
    ):
        fake = types.ModuleType("trac_mcp_server._release")
        fake.RELEASE_SHA = value
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", fake
        )
        assert release_sha() is None


class TestFormatServerVersion:
    """serverInfo.version carries the commit when one is known."""

    def test_plain_version_without_a_sha(self):
        assert format_server_version("2.2.0", None) == "2.2.0"

    def test_local_segment_with_the_first_12_of_the_sha(self):
        sha = "0123456789abcdef" * 2 + "01234567"
        assert (
            format_server_version("2.2.0", sha) == "2.2.0+g0123456789ab"
        )

    def test_a_dirty_sha_is_marked_dirty(self):
        sha = "0123456789abcdef" * 2 + "01234567" + "-dirty"
        assert (
            format_server_version("2.2.0", sha)
            == "2.2.0+g0123456789ab.dirty"
        )


class TestFormatCliVersion:
    """``--version`` names the build commit (Trac /trac_mcp_server
    #230); without one it says so instead of printing a bare version
    that reads as a complete answer."""

    SHA = "0123456789abcdef" * 2 + "01234567"

    def test_a_sha_gives_the_server_form(self):
        assert (
            format_cli_version("3.0.0", self.SHA)
            == "3.0.0+g0123456789ab"
        )

    def test_a_dirty_sha_is_marked_dirty(self):
        assert (
            format_cli_version("3.0.0", self.SHA + "-dirty")
            == "3.0.0+g0123456789ab.dirty"
        )

    def test_no_sha_says_the_commit_is_unknown(self):
        assert (
            format_cli_version("3.0.0", None)
            == "3.0.0 (commit unknown)"
        )

    def test_an_empty_sha_says_the_commit_is_unknown(self):
        assert (
            format_cli_version("3.0.0", "") == "3.0.0 (commit unknown)"
        )


class TestReleaseShaFrozen:
    """A PyInstaller binary has no ``_release`` module (setup.py's
    build_py never runs for it); build.sh bundles the sha as a data
    file under ``sys._MEIPASS`` instead (Trac /trac_mcp_server #230)."""

    SHA = "0123456789abcdef" * 2 + "01234567"
    FILE = "trac_mcp_server_RELEASE_SHA"

    @pytest.fixture(autouse=True)
    def no_release_module(self, monkeypatch):
        # an editable checkout has no _release.py; guard it anyway
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", None
        )

    @pytest.fixture
    def meipass(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(
            sys, "_MEIPASS", str(tmp_path), raising=False
        )
        return tmp_path

    def test_a_valid_file_is_the_sha(self, meipass):
        (meipass / self.FILE).write_text(self.SHA + "\n")
        assert release_sha() == self.SHA

    def test_a_dirty_file_is_returned_as_written(self, meipass):
        (meipass / self.FILE).write_text(self.SHA + "-dirty")
        assert release_sha() == self.SHA + "-dirty"

    @pytest.mark.parametrize(
        "text",
        [
            "main",
            "0123456789abcdef" * 2 + "0123456",
            "",
            "0123456789ABCDEF" * 2 + "01234567",
            "0123456789abcdef" * 2 + "01234567-dirt",
        ],
    )
    def test_a_malformed_file_is_none(self, meipass, text):
        (meipass / self.FILE).write_text(text)
        assert release_sha() is None

    def test_a_missing_file_is_none(self, meipass):
        assert release_sha() is None

    def test_an_unreadable_file_is_none(self, meipass):
        # a directory where the file should be: read_text raises OSError
        (meipass / self.FILE).mkdir()
        assert release_sha() is None

    def test_an_undecodable_file_is_none(self, meipass):
        (meipass / self.FILE).write_bytes(
            b"\xff\xfe" + self.SHA.encode()
        )
        assert release_sha() is None

    def test_not_frozen_ignores_the_file(self, tmp_path, monkeypatch):
        (tmp_path / self.FILE).write_text(self.SHA)
        monkeypatch.setattr(sys, "frozen", False, raising=False)
        monkeypatch.setattr(
            sys, "_MEIPASS", str(tmp_path), raising=False
        )
        assert release_sha() is None

    def test_the_release_module_wins_over_the_file(
        self, meipass, monkeypatch
    ):
        (meipass / self.FILE).write_text(self.SHA)
        fake = types.ModuleType("trac_mcp_server._release")
        fake.RELEASE_SHA = "b" * 40
        monkeypatch.setitem(
            sys.modules, "trac_mcp_server._release", fake
        )
        assert release_sha() == "b" * 40


class TestCliVersion:
    def test_is_the_package_version_and_the_release_sha(
        self, monkeypatch
    ):
        from trac_mcp_server import version as version_module

        monkeypatch.setattr(
            version_module, "release_sha", lambda: "c" * 40
        )
        assert (
            cli_version()
            == f"{trac_mcp_server.__version__}+g{'c' * 12}"
        )

    def test_says_unknown_without_a_sha(self, monkeypatch):
        from trac_mcp_server import version as version_module

        monkeypatch.setattr(version_module, "release_sha", lambda: None)
        assert (
            cli_version()
            == f"{trac_mcp_server.__version__} (commit unknown)"
        )
