"""build.sh runs its two PyInstaller builds side by side (Trac
/trac_mcp_server #366).

The real build.sh is run from a copy of the layout it needs, with stub
``python`` and ``pyinstaller`` on PATH. The pyinstaller stub records its
command line, one argument per line, and its PYINSTALLER_CONFIG_DIR, then
writes the "binary" the verification step runs. Nothing real is built.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(
    BASH is None, reason="bash is not on PATH"
)

SHA = "0123456789abcdef0123456789abcdef01234567"
NAMES = ("trac-mcp-server", "trac-convert")


def _build(tmp_path, failing=None, code=0, smoke_code=0):
    """Run build.sh; the build named ``failing`` exits ``code``, and the
    built binaries exit ``smoke_code``."""
    assert BASH is not None
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(REPO / "build.sh", root / "build.sh")
    shutil.copy(REPO / "scripts" / "ci_steps.sh", root / "scripts")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    records = tmp_path / "records"
    records.mkdir()
    scratch = tmp_path / "tmpdir"
    scratch.mkdir()
    python = bin_dir / "python"
    # `-c "import PyInstaller"` passes; the other `-c` asks for the sha.
    python.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        f'*release_sha*) echo "{SHA}" ;;\n'
        "esac\n"
    )
    python.chmod(0o755)
    other = {NAMES[0]: NAMES[1], NAMES[1]: NAMES[0]}
    stub = bin_dir / "pyinstaller"
    stub.write_text(
        "#!/bin/sh\n"
        "name=trac-mcp-server\n"
        'case " $* " in *" --name trac-convert "*) name=trac-convert ;; esac\n'
        f'printf "%s\\n" "$@" >"{records}/$name.args"\n'
        f'echo "$PYINSTALLER_CONFIG_DIR" >"{records}/$name.config"\n'
        # Both builds must be under way at once.
        f'case "$name" in {NAMES[0]}) peer={other[NAMES[0]]} ;; '
        f"*) peer={other[NAMES[1]]} ;; esac\n"
        "n=0\n"
        f'while [ ! -e "{records}/$peer.args" ]; do\n'
        "    n=$((n + 1))\n"
        '    [ "$n" -gt 200 ] && { echo "alone"; exit 9; }\n'
        "    sleep 0.05\n"
        "done\n"
        'echo "$name: first line"\n'
        'echo "$name: last line" >&2\n'
        f'[ "$name" = "{failing}" ] && exit {code}\n'
        "mkdir -p dist\n"
        "printf '#!/bin/sh\\necho %s 1.0+g"
        f'{SHA[:12]}\\nexit {smoke_code}\\n\' "$name" >"dist/$name"\n'
        'chmod 755 "dist/$name"\n'
    )
    stub.chmod(0o755)
    result = subprocess.run(
        [BASH, str(root / "build.sh")],
        cwd=root,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "TMPDIR": str(scratch),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert list(scratch.iterdir()) == [], "temp file left behind"
    return result, root, records


def _value(args, flag):
    assert args.count(flag) == 1, args
    return args[args.index(flag) + 1]


def test_each_build_has_its_own_directories_and_absolute_paths(
    tmp_path,
):
    result, root, records = _build(tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout.splitlines()[-1] == (
        "Build complete. Binaries in dist/."
    )
    entries = {
        "trac-mcp-server": "src/trac_mcp_server/mcp/__main__.py",
        "trac-convert": "src/trac_mcp_server/cli/__main__.py",
    }
    for name, entry in entries.items():
        args = (records / f"{name}.args").read_text().splitlines()
        own = root / "build" / name
        assert _value(args, "--workpath") == str(own / "work")
        assert _value(args, "--specpath") == str(own)
        assert (records / f"{name}.config").read_text() == (
            f"{own / 'cache'}\n"
        )
        assert _value(args, "--paths") == str(root / "src")
        assert args[-1] == str(root / entry)
        assert "--clean" in args
        assert "--distpath" not in args, "dist/ stays the output"
        data = [
            args[i + 1] for i, a in enumerate(args) if a == "--add-data"
        ]
        assert data and all(d.startswith("/") for d in data), data


@pytest.mark.parametrize(
    "failing, code, expected",
    [
        ("trac-mcp-server", 1, 1),
        ("trac-convert", 1, 1),
        # PyInstaller's own exit 2 is still a failed build.
        ("trac-mcp-server", 2, 1),
        ("trac-convert", 127, 2),
    ],
)
def test_one_failing_build_fails_and_shows_its_output(
    tmp_path, failing, code, expected
):
    result, _root, records = _build(
        tmp_path, failing=failing, code=code
    )
    assert result.returncode == expected, (result.stdout, result.stderr)
    assert (
        f"{failing}: first line\n{failing}: last line\n"
        in result.stdout
    )
    assert sorted(p.name for p in records.glob("*.args")) == [
        "trac-convert.args",
        "trac-mcp-server.args",
    ]
    errors = result.stderr.splitlines()
    assert errors[-1] == f"build.sh: exits {expected}"
    assert errors[0].startswith("build.sh: step pyinstaller (")
    assert f" exited {code}; " in errors[0]
    assert "Smoke:" not in result.stdout
    assert "Build complete" not in result.stdout


@pytest.mark.parametrize("smoke_code", [1, 2, 127])
def test_a_binary_that_does_not_start_is_a_failed_build(
    tmp_path, smoke_code
):
    # ci.sh reads build.sh's 2 and 127 as "could not run"; a binary that
    # was built and does not answer --version is a broken change.
    result, _root, _records = _build(tmp_path, smoke_code=smoke_code)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert (
        f"trac-mcp-server --version exited {smoke_code}"
        in result.stdout
    )
    assert "Build complete" not in result.stdout
