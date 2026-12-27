"""Offline guard for ci-live.sh's credential probe (Trac /trac_mcp_server #128).

The probe is a ``python -`` heredoc. It once called ``load_dotenv(".env")``,
which reads only the cwd, so a git worktree nested in the main checkout
(``.claude/worktrees/*``, no ``.env`` of its own because it is gitignored)
failed the probe before pytest ran, although ``tests/conftest.py``'s bare
``load_dotenv()`` finds the main checkout's ``.env`` by walking up. These
tests run the real script by subprocess, in a throwaway directory tree, with
a stub ``pytest`` first on PATH so the live suite itself never runs.

``PYTHON_DOTENV_DISABLED`` is removed from the child's environment on
purpose: ci.sh sets it for the whole pytest run, and an inherited value would
make the probe's ``load_dotenv`` a silent no-op, so every case below would
look like "no .env anywhere".
"""

import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "ci-live.sh"
LIBRARY = SCRIPT.parent / "scripts" / "ci_steps.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="bash is not on PATH"
)

SCRUBBED = (
    "TRAC_URL",
    "TRAC_USERNAME",
    "TRAC_PASSWORD",
    "TRAC_USERNAME_2",
    "TRAC_PASSWORD_2",
    "TRAC_INSECURE",
    "PYTHON_DOTENV_DISABLED",
    "CI_WORKERS",
)


def _dotenv(url: str, user: str = "u1") -> str:
    return (
        f"TRAC_URL={url}\n"
        f"TRAC_USERNAME={user}\n"
        "TRAC_PASSWORD=p1\n"
        "TRAC_USERNAME_2=u2\n"
        "TRAC_PASSWORD_2=p2\n"
    )


@pytest.fixture
def layout(tmp_path):
    """tmp_path/parent/child/ci-live.sh, with a stub pytest and python on PATH."""
    child = tmp_path / "parent" / "child"
    child.mkdir(parents=True)
    script = child / "ci-live.sh"
    shutil.copy2(SCRIPT, script)
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    (child / "scripts").mkdir()
    shutil.copy2(LIBRARY, child / "scripts" / "ci_steps.sh")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "pytest"
    stub.write_text('#!/bin/sh\necho "STUB-PYTEST-RAN $@"\nexit 0\n')
    stub.chmod(0o755)
    # The script calls `python -`; make that name resolve to the interpreter
    # running this test, the one that has python-dotenv. A wrapper rather than
    # a symlink: the interpreter then runs from its real path, so venv
    # detection (pyvenv.cfg next to the executable) works as usual.
    wrapper = bin_dir / "python"
    wrapper.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'
    )
    wrapper.chmod(0o755)

    env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
    env["PATH"] = (
        f"{bin_dir}:{Path(sys.executable).parent}:{os.environ['PATH']}"
    )
    return tmp_path, child, script, env


def _run(tmp_path, script, env):
    return subprocess.run(
        ["bash", str(script)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_probe_finds_dotenv_in_an_enclosing_directory(layout):
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    result = _run(tmp_path, script, env)
    assert result.returncode == 0, result.stderr
    assert "STUB-PYTEST-RAN" in result.stdout


def test_probe_refuses_when_no_dotenv_anywhere(layout):
    tmp_path, _child, script, env = layout
    for ancestor in tmp_path.parents:
        if (ancestor / ".env").exists():
            pytest.skip(
                f"{ancestor / '.env'} exists above tmp_path, so find_dotenv "
                "would find it and this case is not hermetic"
            )
    result = _run(tmp_path, script, env)
    # 2, not 1: the suite could not run, which is not a failed run
    # (Trac #279, the exit-code contract in ci-live.sh's header).
    assert result.returncode == 2
    assert "NOT run" in result.stderr
    assert "STUB-PYTEST-RAN" not in result.stdout


def test_probe_prefers_the_checkouts_own_dotenv(layout):
    tmp_path, child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://parent.invalid", user="parent_user")
    )
    (child / ".env").write_text(
        _dotenv("http://child.invalid", user="child_user")
    )
    result = _run(tmp_path, script, env)
    assert result.returncode == 0, result.stderr
    assert [
        line
        for line in result.stdout.splitlines()
        if line.startswith("TRAC_URL=")
    ] == ["TRAC_URL=http://child.invalid as child_user"]
    assert "parent" not in result.stdout


def test_no_arguments_still_runs_the_probe_then_pytest(layout):
    # Trac #161 added `--daemon`; the argument-less path must be the
    # one it always was: probe banner, probe passes, the suite runs.
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    result = _run(tmp_path, script, env)
    assert result.returncode == 0, result.stderr
    assert "=== Live credentials ===" in result.stdout
    # The live half's output is shown whole.
    assert (
        "STUB-PYTEST-RAN tests/ -q --run-live -m live"
        in result.stdout.splitlines()
    )
    assert "=== Live checks passed ===" in result.stdout
    assert "DAEMON SMOKE" not in result.stdout


def test_a_probe_that_crashes_is_exit_2_not_1(layout):
    # Any non-zero exit of the probe is "could not run", not only its own
    # sys.exit(2) paths: a .env that is not UTF-8 makes load_dotenv raise
    # UnicodeDecodeError, which Python exits 1 on (Trac #279).
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_bytes(b"TRAC_URL=\xff\xfe\n")
    result = _run(tmp_path, script, env)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "UnicodeDecodeError" in result.stderr
    assert "NOT run" in result.stderr
    assert "STUB-PYTEST-RAN" not in result.stdout


def _stub_pytest_exiting(layout, code, output="STUB-PYTEST-RAN"):
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    stub = tmp_path / "bin" / "pytest"
    stub.write_text(f'#!/bin/sh\necho "{output}"\nexit {code}\n')
    # The script keeps a copy of pytest's output in a mktemp file to read
    # its verdict; a TMPDIR of our own shows that file is removed after.
    scratch = tmp_path / "tmpdir"
    scratch.mkdir()
    result = _run(tmp_path, script, {**env, "TMPDIR": str(scratch)})
    assert list(scratch.iterdir()) == [], "temp file left behind"
    return result


def test_a_failing_live_suite_is_exit_1(layout):
    result = _stub_pytest_exiting(layout, 1)
    assert result.returncode == 1
    assert "NOT run" not in result.stderr
    assert "STUB-PYTEST-RAN" in result.stdout
    assert "=== Live checks passed ===" not in result.stdout


@pytest.mark.parametrize("code", [2, 3, 4, 5])
def test_a_live_suite_that_did_not_complete_is_exit_2(layout, code):
    # pytest's own codes 2-5: interrupted, internal error, usage error, no
    # tests collected. None of them is a verdict on the change.
    result = _stub_pytest_exiting(layout, code)
    assert result.returncode == 2
    assert "STUB-PYTEST-RAN" in result.stdout
    assert "NOT run" in result.stderr
    assert "not a passing result" in result.stderr
    assert "=== Live checks passed ===" not in result.stdout


@pytest.mark.parametrize("count", ["1 error", "3 errors"])
def test_a_collection_error_is_exit_1(layout, count):
    # pytest also exits 2 when a test module fails to import. That is a
    # broken change, not a broken environment, so it is a failure (Trac
    # #279). The line is pytest's own summary, streamed through unchanged.
    line = f"!!!!!!! Interrupted: {count} during collection !!!!!!!"
    result = _stub_pytest_exiting(layout, 2, output=line)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert line in result.stdout
    assert "=== Live checks passed ===" not in result.stdout


def test_an_interruption_without_collection_errors_stays_exit_2(layout):
    line = "!!!!!!! KeyboardInterrupt !!!!!!!"
    result = _stub_pytest_exiting(layout, 2, output=line)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert line in result.stdout
    assert "NOT run" in result.stderr


def _reference_dotenv(layout):
    """The enclosing ``.env``, its passwords replaced by references."""
    tmp_path = layout[0]
    text = _dotenv("http://fake.invalid")
    text = text.replace("=p1\n", "=pass:store/entry-one\n")
    text = text.replace("=p2\n", "=pass:store/entry-two\n")
    (tmp_path / "parent" / ".env").write_text(text)


def test_an_unresolved_reference_is_not_run(layout):
    # A `pass:<entry>` value is a reference a wrapper resolves into the
    # environment. Without the wrapper load_dotenv hands the text itself to
    # Trac as the password, and the answer is a 401 that reads like a wrong
    # password (Trac #356).
    tmp_path, _child, script, env = layout
    _reference_dotenv(layout)
    result = _run(tmp_path, script, env)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert (
        "Unresolved: TRAC_PASSWORD, TRAC_PASSWORD_2\n" in result.stderr
    )
    assert "NOT run" in result.stderr
    # The text after `pass:` could be a real password that starts that way.
    assert "store/entry" not in result.stdout + result.stderr
    assert "STUB-PYTEST-RAN" not in result.stdout


def test_one_unresolved_reference_is_enough_to_stop(layout):
    tmp_path, _child, script, env = layout
    _reference_dotenv(layout)
    result = _run(
        tmp_path, script, {**env, "TRAC_PASSWORD": "resolved"}
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "Unresolved: TRAC_PASSWORD_2\n" in result.stderr
    assert "STUB-PYTEST-RAN" not in result.stdout


def test_resolved_values_beat_the_references_and_reach_pytest(layout):
    # What a wrapper does: the values are exported, .env keeps the text.
    tmp_path, _child, script, env = layout
    _reference_dotenv(layout)
    (tmp_path / "bin" / "pytest").write_text(
        '#!/bin/sh\necho "STUB-PYTEST-GOT $TRAC_PASSWORD $TRAC_PASSWORD_2"\n'
    )
    result = _run(
        tmp_path,
        script,
        {**env, "TRAC_PASSWORD": "r1", "TRAC_PASSWORD_2": "r2"},
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    # Both halves: the offline one's line is its PASS line.
    lines = result.stdout.splitlines()
    assert "STUB-PYTEST-GOT r1 r2" in lines
    assert any(
        line.startswith("PASS offline tests (")
        and line.endswith("): STUB-PYTEST-GOT r1 r2")
        for line in lines
    )


def _halves(layout, body="", workers=None):
    """Run ci-live.sh with a pytest stub that records its arguments, one
    command line per call, then runs ``body``."""
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    calls = tmp_path / "calls"
    (tmp_path / "bin" / "pytest").write_text(
        f'#!/bin/sh\necho "$*" >>"{calls}"\n{body}'
    )
    if workers is not None:
        env = {**env, "CI_WORKERS": workers}
    result = _run(tmp_path, script, env)
    ran = calls.read_text().splitlines() if calls.exists() else []
    return result, sorted(ran)


def test_the_two_halves_are_split_by_the_live_marker(layout):
    result, ran = _halves(layout, workers="5")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert ran == [
        "tests/ -q --run-live -m live",
        "tests/ -q --run-live -m not live -n 5",
    ]


def test_the_default_workers_reach_the_offline_half(layout):
    result, ran = _halves(layout)
    assert result.returncode == 0, (result.stdout, result.stderr)
    cpus = os.sysconf("SC_NPROCESSORS_ONLN")
    assert ran == [
        "tests/ -q --run-live -m live",
        f"tests/ -q --run-live -m not live -n {max(2, cpus // 2)}",
    ]


def test_an_invalid_ci_workers_runs_neither_half(layout):
    result, ran = _halves(layout, workers="many")
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "CI_WORKERS" in result.stderr
    assert ran == []


@pytest.mark.parametrize(
    "failing, passing",
    [("not live", "live"), ("live", "not live")],
)
def test_either_half_failing_fails_the_script(layout, failing, passing):
    body = (
        f'case "$*" in *"-m {failing}"*) echo first; echo boom; exit 1 ;; esac\n'
        "echo fine\n"
    )
    result, ran = _halves(layout, body=body)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert len(ran) == 2, "the other half still runs"
    assert "first\nboom\n" in result.stdout
    assert result.stderr.splitlines()[-1] == "ci-live.sh: exits 1"
    assert "=== Live checks passed ===" not in result.stdout


def test_the_halves_really_overlap(layout):
    # Each waits, boundedly, for the other to have started.
    tmp_path = layout[0]
    body = (
        'case "$*" in *"not live"*) me=off peer=on ;; *) me=on peer=off ;; esac\n'
        f'touch "{tmp_path}/started.$me"\n'
        "n=0\n"
        f'while [ ! -e "{tmp_path}/started.$peer" ]; do\n'
        "    n=$((n + 1))\n"
        '    [ "$n" -gt 200 ] && { echo alone; exit 1; }\n'
        "    sleep 0.05\n"
        "done\n"
    )
    result, _ran = _halves(layout, body=body)
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.parametrize(
    "preset, expected",
    [({}, "700"), ({"STEPS_GRACE": "5", "STEPS_INT_WAIT": "5"}, "5")],
)
def test_an_interrupted_live_run_waits_longer_than_a_trac_request(
    layout, preset, expected
):
    # 70 s: rpc_timeout is 60 s. Read from bash's trace of the run, so
    # that nothing has to wait that long.
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    result = subprocess.run(
        ["bash", "-x", str(script)],
        cwd=tmp_path,
        env={**env, **preset},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    for name in ("STEPS_GRACE", "STEPS_INT_WAIT"):
        set_to = re.findall(rf"^\++ {name}=(\d+)$", result.stderr, re.M)
        assert set_to[-1] == expected, (name, set_to)


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_an_interrupted_live_run_ends_when_the_cleanup_does(layout):
    # A Ctrl-C: the long waits are a ceiling, not a pause.
    # The stub sleeps in short steps: a signal that lands just before a
    # sleep enters the kernel does not wake it, and Python acts on it only
    # when that sleep ends (Trac #371).
    tmp_path, _child, script, env = layout
    (tmp_path / "parent" / ".env").write_text(
        _dotenv("http://fake.invalid")
    )
    (tmp_path / "bin" / "pytest").write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "half = 'off' if 'not live' in sys.argv else 'on'\n"
        "try:\n"
        f"    with open({str(tmp_path)!r} + '/up.' + half, 'w') as f:\n"
        "        print(os.getpid(), file=f)\n"
        "    for _ in range(1200):\n"
        "        time.sleep(0.05)\n"
        "finally:\n"
        "    time.sleep(0.5)\n"
        f"    open({str(tmp_path)!r} + '/cleaned.' + half, 'w').close()\n"
    )
    proc = subprocess.Popen(
        ["bash", str(script)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        # An ignored SIGINT (a suite run in the background) is inherited.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )
    try:
        up = [tmp_path / "up.on", tmp_path / "up.off"]
        deadline = time.monotonic() + 30
        while not all(
            p.exists() and p.read_text().endswith("\n") for p in up
        ):
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, "stubs never started"
            time.sleep(0.02)
        os.killpg(proc.pid, signal.SIGINT)
        out, err = proc.communicate(timeout=30)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert proc.returncode == 2, (out, err)
    assert (tmp_path / "cleaned.on").exists()
    assert (tmp_path / "cleaned.off").exists()
