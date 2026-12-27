"""ci.sh runs its steps side by side and keeps the three-state exit code
(Trac /trac_mcp_server #279, #366).

Exit 0 clean, 1 a check failed (fix the change), 2 could not run (fix the
environment), whatever code the failing step itself exited with. The
environment step runs alone first; ruff (twice), pyright, pytest and
build.sh then start together, all run to the end, each failing one is
named with its output whole, and a failed check decides over a step that
could not run. These tests run the real ci.sh by subprocess with every
tool it calls replaced by a stub on PATH and a stub build.sh in the
working directory (ci.sh runs ``bash build.sh`` from there). Nothing real
is started, except the one test that pins what pytest-xdist itself does.
"""

import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(
    BASH is None, reason="bash is not on PATH"
)

STUBS = ("python", "ruff", "pyright", "pytest", "pip", "pyinstaller")
COLLECTION_ERROR = (
    "!!!!!!! Interrupted: 2 errors during collection !!!!!!!"
)
FIX_CHANGE = "a check failed: fix the change"
FIX_ENV = "could not run: fix the environment"
STEP_NAMES = ("ruff-check", "ruff-format", "pyright", "pytest", "build")


def _script(path, body):
    path.write_text(f"#!/bin/sh\n{body}")
    path.chmod(0o755)


def _layout(tmp_path, failing=None, build_code=0, bodies=None):
    """Stubs for every tool, all passing, except those in ``failing``
    ({stub: (code, output)}); ``bodies`` replaces a stub's whole script.
    Each stub appends its command line to ``calls``."""
    failing = failing or {}
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    calls.touch()
    for name in STUBS:
        rc, said = failing.get(name, (0, ""))
        body = (
            f'echo "{name} $*" >>"{calls}"\n'
            f'echo "STUB-{name} $*"\necho "{said}"\nexit {rc}\n'
        )
        _script(bin_dir / name, (bodies or {}).get(name, body))
    (tmp_path / "build.sh").write_text(
        f'echo "build" >>"{calls}"\necho "STUB-build first"\n'
        f'echo "STUB-build last"\nexit {build_code}\n'
    )
    (tmp_path / "tmpdir").mkdir()
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path / "tmpdir"),
    }


def _run(tmp_path, env):
    assert BASH is not None
    result = subprocess.run(
        [BASH, str(REPO / "ci.sh")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert list((tmp_path / "tmpdir").iterdir()) == [], "temp left"
    return result


def _gate(tmp_path, **kwargs):
    return _run(tmp_path, _layout(tmp_path, **kwargs))


def _calls(tmp_path):
    """The names of the steps that started, sorted."""
    names = []
    for line in (tmp_path / "calls").read_text().splitlines():
        words = line.split()
        if words[0] == "ruff":
            names.append(f"ruff-{words[1]}")
        elif words[0] == "python":
            names.append("env")
        else:
            names.append(words[0])
    return sorted(names)


EVERY_STEP = sorted(("env", *STEP_NAMES))


def test_every_step_passing_is_exit_0(tmp_path):
    result = _gate(tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stderr == ""
    assert _calls(tmp_path) == EVERY_STEP
    lines = result.stdout.splitlines()
    assert lines[-1] == "=== All checks passed ==="
    passed = sorted(
        line.split(" (")[0]
        for line in lines
        if line.startswith("PASS ")
    )
    assert passed == [
        "PASS build",
        "PASS environment",
        "PASS pyright",
        "PASS pytest",
        "PASS ruff check",
        "PASS ruff format",
    ]
    # A passing step shows its last non-empty line only.
    assert any(
        line.startswith("PASS build (")
        and line.endswith(" s): STUB-build last")
        for line in lines
    )
    assert "STUB-build first" not in result.stdout


@pytest.mark.parametrize(
    "stub, code, output, step, expected",
    [
        # check_env.py runs as `python scripts/check_env.py`: any refusal
        # means the environment does not match, never the change.
        ("python", 1, "", "env (python scripts/check_env.py)", 2),
        ("python", 2, "", "env (python scripts/check_env.py)", 2),
        ("ruff", 1, "", "ruff (ruff check ", 1),
        ("ruff", 2, "", "ruff (ruff check ", 2),
        ("pyright", 1, "", "pyright (env ", 1),
        ("pyright", 3, "", "pyright (env ", 2),
        ("pytest", 1, "", "pytest (env ", 1),
        ("pytest", 2, COLLECTION_ERROR, "pytest (env ", 1),
        (
            "pytest",
            2,
            "!!!!!!! KeyboardInterrupt !!!!!!!",
            "pytest (env ",
            2,
        ),
        ("pytest", 3, "", "pytest (env ", 2),
        ("pytest", 4, "", "pytest (env ", 2),
        ("pytest", 5, "", "pytest (env ", 2),
    ],
)
def test_a_failing_step_exits_with_the_mapped_code(
    tmp_path, stub, code, output, step, expected
):
    result = _gate(tmp_path, failing={stub: (code, output)})
    assert result.returncode == expected, (result.stdout, result.stderr)
    meaning = FIX_CHANGE if expected == 1 else FIX_ENV
    errors = result.stderr.splitlines()
    assert any(
        line.startswith(f"ci.sh: step {step}")
        and line.endswith(f") exited {code}; {meaning}")
        for line in errors
    ), errors
    assert errors[-1] == f"ci.sh: exits {expected}"
    assert "=== All checks passed ===" not in result.stdout
    # The step's output is shown whole, the first line included.
    assert f"STUB-{stub} " in result.stdout
    if output:
        assert output in result.stdout.splitlines()
    if stub == "python":
        assert _calls(tmp_path) == ["env"], "env is fatal"
    else:
        assert _calls(tmp_path) == EVERY_STEP


@pytest.mark.parametrize(
    "code, expected", [(127, 2), (2, 1), (1, 1), (3, 1)]
)
def test_a_failing_build_exits_with_the_mapped_code(
    tmp_path, code, expected
):
    result = _gate(tmp_path, build_code=code)
    assert result.returncode == expected, (result.stdout, result.stderr)
    meaning = FIX_CHANGE if expected == 1 else FIX_ENV
    assert result.stderr.splitlines() == [
        f"ci.sh: step build (bash build.sh) exited {code}; {meaning}",
        f"ci.sh: exits {expected}",
    ]
    assert "STUB-build first\nSTUB-build last\n" in result.stdout
    assert "=== All checks passed ===" not in result.stdout


def test_a_syntax_error_in_build_sh_is_a_failed_check(tmp_path):
    # bash itself exits 2 for it, which must not read as "could not run".
    env = _layout(tmp_path)
    (tmp_path / "build.sh").write_text(
        "if true; then\n    echo unclosed\n"
    )
    result = _run(tmp_path, env)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert result.stderr.splitlines()[-1] == "ci.sh: exits 1"


def test_every_step_runs_and_each_failure_is_shown_whole(tmp_path):
    result = _gate(
        tmp_path,
        failing={"ruff": (1, "ruff said"), "pytest": (1, "a test")},
        build_code=1,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert _calls(tmp_path) == EVERY_STEP
    out = result.stdout
    assert (
        "STUB-ruff check src/ tests/ scripts/ plugins/\nruff said\n"
        in out
    )
    assert (
        "STUB-ruff format --check src/ tests/ scripts/ plugins/\n"
        "ruff said\n"
    ) in out
    assert "a test\n" in out
    assert "STUB-build first\nSTUB-build last\n" in out
    named = [
        line.split("ci.sh: step ")[1].split(" (")[0]
        for line in result.stderr.splitlines()
        if line.startswith("ci.sh: step ")
    ]
    assert named == ["ruff", "ruff", "pytest", "build"]
    assert result.stderr.splitlines()[-1] == "ci.sh: exits 1"


def test_a_failed_check_outweighs_a_step_that_cannot_run(tmp_path):
    # pyright (waited for before pytest) cannot run, pytest fails.
    result = _gate(
        tmp_path, failing={"pyright": (3, ""), "pytest": (1, "")}
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    errors = result.stderr.splitlines()
    assert len(errors) == 3, errors
    assert errors[0].startswith("ci.sh: step pyright ")
    assert errors[0].endswith(f"exited 3; {FIX_ENV}")
    assert errors[1].startswith("ci.sh: step pytest ")
    assert errors[1].endswith(f"exited 1; {FIX_CHANGE}")
    assert errors[2] == "ci.sh: exits 1"


def test_two_steps_that_cannot_run_are_exit_2(tmp_path):
    result = _gate(
        tmp_path, failing={"pyright": (3, ""), "pytest": (4, "")}
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    errors = result.stderr.splitlines()
    assert len(errors) == 3, errors
    assert errors[0].endswith(f"exited 3; {FIX_ENV}")
    assert errors[1].endswith(f"exited 4; {FIX_ENV}")
    assert errors[2] == "ci.sh: exits 2"


def _meet(tmp_path, me, others):
    """Shell: leave a marker and wait, boundedly, for the others'."""
    marks = " ".join(f'"{tmp_path}/started.{o}"' for o in others)
    return (
        f'touch "{tmp_path}/started.{me}"\n'
        f"for mark in {marks}; do\n"
        "    n=0\n"
        '    while [ ! -e "$mark" ]; do\n'
        "        n=$((n + 1))\n"
        '        [ "$n" -gt 200 ] && { echo "alone: $mark"; exit 1; }\n'
        "        sleep 0.05\n"
        "    done\n"
        "done\n"
    )


def test_the_steps_really_overlap(tmp_path):
    # Each of the five waits for the other four to have started, so a
    # serial run (or any step held back) fails.
    meet = {n: _meet(tmp_path, n, STEP_NAMES) for n in STEP_NAMES}
    env = _layout(
        tmp_path,
        bodies={
            "ruff": (
                'if [ "$1" = check ]; then\n'
                f"{meet['ruff-check']}"
                f"else\n{meet['ruff-format']}fi\n"
            ),
            "pyright": meet["pyright"],
            "pytest": meet["pytest"],
        },
    )
    (tmp_path / "build.sh").write_text(meet["build"])
    result = _run(tmp_path, env)
    assert result.returncode == 0, (result.stdout, result.stderr)


def _pytest_args(tmp_path):
    return [
        line
        for line in (tmp_path / "calls").read_text().splitlines()
        if line.startswith("pytest ")
    ]


@pytest.mark.parametrize("cpus, workers", [(16, 8), (1, 2), (6, 3)])
def test_the_default_workers_are_half_the_cpus_at_least_2(
    tmp_path, cpus, workers
):
    env = _layout(tmp_path)
    _script(tmp_path / "bin" / "getconf", f"echo {cpus}\n")
    result = _run(tmp_path, env)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert _pytest_args(tmp_path) == [f"pytest tests/ -n {workers}"]


@pytest.mark.parametrize("value", ["0", "1", "12"])
def test_ci_workers_overrides_the_default(tmp_path, value):
    env = _layout(tmp_path)
    result = _run(tmp_path, {**env, "CI_WORKERS": value})
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert _pytest_args(tmp_path) == [f"pytest tests/ -n {value}"]


@pytest.mark.parametrize("value", ["", "auto", "-1", "1.5", "4 "])
def test_an_invalid_ci_workers_is_exit_2_before_any_step(
    tmp_path, value
):
    env = _layout(tmp_path)
    result = _run(tmp_path, {**env, "CI_WORKERS": value})
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert len(result.stderr.splitlines()) == 1
    assert "CI_WORKERS" in result.stderr
    assert _calls(tmp_path) == []


def _gone(pid):
    """Whether ``pid`` is dead (a zombie counts)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def _default_sigint():
    # bash cannot trap a signal that was ignored when it started, as
    # SIGINT is when the suite itself runs in the background.
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def _await(proc, pidfiles):
    deadline = time.monotonic() + 30
    while not all(
        p.exists() and p.read_text().endswith("\n") for p in pidfiles
    ):
        assert proc.poll() is None, "the script ended early"
        assert time.monotonic() < deadline, "stubs never started"
        time.sleep(0.02)
    return [int(p.read_text()) for p in pidfiles]


def _kill_session(proc):
    # The session holds only what this test started.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _interrupt(tmp_path, env, signum, pidfiles, group=False):
    """Start ci.sh, wait until every file of ``pidfiles`` holds a pid,
    signal ci.sh alone (or, with ``group``, its process group), and check
    nothing of it is left."""
    assert BASH is not None

    proc = subprocess.Popen(
        [BASH, str(REPO / "ci.sh")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=_default_sigint,
    )
    try:
        pids = _await(proc, pidfiles)
        if group:
            os.killpg(proc.pid, signum)
        else:
            proc.send_signal(signum)
        out, err = proc.communicate(timeout=20)
        left = [pid for pid in pids if not _gone(pid)]
    finally:
        _kill_session(proc)
    assert proc.returncode == 2, (out, err)
    assert left == [], "a process survived"
    assert list((tmp_path / "tmpdir").iterdir()) == [], "temp left"
    verdict = "ci.sh: interrupted, this run gives no verdict"
    lines = err.splitlines()
    if group:
        # bash 5.2 itself may print a parse error here, when the signal
        # lands while it is parsing; only our own notices are checked.
        assert lines[-1] == verdict
        assert not [
            line
            for line in lines
            if "Killed" in line or "_step_run" in line
        ], err
    else:
        # The one line: bash's own "Killed" notice for a step came before
        # or after it by chance.
        assert lines == [verdict]
    assert "=== All checks passed ===" not in out
    assert "FAIL " not in out


def _sleeper(tmp_path, name):
    return (
        f'echo $$ >"{tmp_path}/{name}.pid"\n'
        "sleep 60 &\n"
        f'echo $! >"{tmp_path}/{name}-child.pid"\n'
        "wait\n"
    )


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_stops_every_step_and_exits_2(tmp_path, signum):
    env = _layout(
        tmp_path, bodies={"pytest": _sleeper(tmp_path, "pytest")}
    )
    _interrupt(
        tmp_path,
        # The child, a shell's background job, ignores SIGINT: TERM ends
        # it, after waits (tenths of a second) kept short here.
        {**env, "STEPS_GRACE": "3", "STEPS_INT_WAIT": "3"},
        signum,
        [tmp_path / "pytest.pid", tmp_path / "pytest-child.pid"],
    )


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_a_signal_also_stops_what_build_sh_runs(tmp_path):
    # The real build.sh, which has a temp directory and steps of its own.
    env = _layout(
        tmp_path,
        bodies={
            "python": "exit 0\n",
            "pyinstaller": (
                'case " $* " in\n'
                '*" trac-convert "*) name=convert ;;\n'
                "*) name=server ;;\n"
                "esac\n"
                'echo $$ >"' + str(tmp_path) + '/$name.pid"\n'
                "exec sleep 60\n"
            ),
        },
    )
    shutil.copy(REPO / "build.sh", tmp_path / "build.sh")
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO / "scripts" / "ci_steps.sh", tmp_path / "scripts")
    _interrupt(
        tmp_path,
        env,
        signal.SIGTERM,
        [tmp_path / "server.pid", tmp_path / "convert.pid"],
    )


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
@pytest.mark.parametrize(
    "signum, group, extra",
    [
        # A terminal's Ctrl-C: every process has had its SIGINT.
        (signal.SIGINT, True, {}),
        # Only the script had it: the grace runs out (tenths of a
        # second), then the steps get theirs.
        (signal.SIGINT, False, {"STEPS_GRACE": "3"}),
        (signal.SIGTERM, False, {}),
    ],
    ids=["int-group", "int-script", "term-script"],
)
def test_an_interrupted_step_finishes_its_cleanup(
    tmp_path, signum, group, extra
):
    # What pytest's finally blocks and fixture teardown need: a SIGINT,
    # once, and time.
    # Short sleeps: one long one can miss the signal (Trac #371).
    stub = (
        f"#!{sys.executable}\n"
        "import os, time\n"
        "try:\n"
        f"    with open({str(tmp_path / 'pytest.pid')!r}, 'w') as f:\n"
        "        print(os.getpid(), file=f)\n"
        "    for _ in range(1200):\n"
        "        time.sleep(0.05)\n"
        "finally:\n"
        "    time.sleep(0.5)\n"
        f"    open({str(tmp_path / 'cleaned')!r}, 'w').close()\n"
    )
    env = _layout(tmp_path)
    (tmp_path / "bin" / "pytest").write_text(stub)
    _interrupt(
        tmp_path,
        {**env, **extra},
        signum,
        [tmp_path / "pytest.pid"],
        group=group,
    )
    assert (tmp_path / "cleaned").exists(), "cleanup was cut off"


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_a_step_that_ignores_int_and_term_is_killed(tmp_path):
    env = _layout(
        tmp_path,
        bodies={
            "pytest": (
                "trap '' INT TERM\n"
                f'echo $$ >"{tmp_path}/pytest.pid"\n'
                "exec sleep 60\n"
            )
        },
    )
    _interrupt(
        tmp_path,
        {**env, "STEPS_INT_WAIT": "3", "STEPS_TERM_WAIT": "3"},
        signal.SIGTERM,
        [tmp_path / "pytest.pid"],
    )


def _slow_step(tmp_path):
    """Shell: start a step that would run for a minute."""
    return (
        "step_start env slow sh -c "
        f"'echo $$ >\"{tmp_path}/slow.pid\"; exec sleep 60'\n"
    )


def _library_script(tmp_path, body):
    """Start a script that uses ci_steps.sh, with 7 as its "could not
    run" code, and runs ``body``. Its stderr goes to a file, and its
    stdout is for the caller, so that a surviving step cannot hold up the
    test."""
    assert BASH is not None
    script = tmp_path / "steps.sh"
    script.write_text(
        "set -e\n"
        f'. "{REPO}/scripts/ci_steps.sh"\n'
        "steps_init steps.sh 7\n"
        f"{body}"
    )
    (tmp_path / "tmpdir").mkdir()
    with open(tmp_path / "err", "w") as err:
        return subprocess.Popen(
            [BASH, str(script)],
            env={
                "PATH": "/usr/bin:/bin",
                "TMPDIR": str(tmp_path / "tmpdir"),
            },
            stdout=subprocess.PIPE,
            stderr=err,
            start_new_session=True,
            preexec_fn=_default_sigint,
        )


def _ends(tmp_path, proc):
    """The script's exit code, after checking it left nothing behind."""
    try:
        code = proc.wait(timeout=20)
        pid = int((tmp_path / "slow.pid").read_text())
        assert _gone(pid), "the step survived"
    finally:
        _kill_session(proc)
    assert list((tmp_path / "tmpdir").iterdir()) == [], "temp left"
    return code


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_a_reader_that_goes_away_stops_the_steps(tmp_path):
    # `./ci-live.sh | head`: the next line written raises SIGPIPE. The
    # quick step is waited for first, so its line is written while the
    # slow one still runs.
    proc = _library_script(
        tmp_path,
        "step_start env quick sh -c "
        f"'until [ -e \"{tmp_path}/closed\" ]; do sleep 0.02; done'\n"
        f"{_slow_step(tmp_path)}"
        "steps_wait\n",
    )
    assert proc.stdout is not None
    try:
        _await(proc, [tmp_path / "slow.pid"])
        proc.stdout.close()
        (tmp_path / "closed").touch()
    except BaseException:
        _kill_session(proc)
        raise
    assert _ends(tmp_path, proc) == 7
    assert (tmp_path / "err").read_text().splitlines()[-1] == (
        "steps.sh: interrupted, this run gives no verdict"
    )


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_an_early_exit_stops_the_steps_and_keeps_its_code(tmp_path):
    proc = _library_script(
        tmp_path,
        f"{_slow_step(tmp_path)}"
        f'until [ -s "{tmp_path}/slow.pid" ]; do sleep 0.02; done\n'
        "exit 3\n",
    )
    assert _ends(tmp_path, proc) == 3


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
def test_the_traps_do_nothing_in_a_child_process(tmp_path):
    # A step's wrapper has the script's traps until it sets its own, and
    # a group signal can reach it there. Run each trap's action in a
    # subshell: it must leave the steps and the temp directory alone.
    proc = _library_script(
        tmp_path,
        f"{_slow_step(tmp_path)}"
        f'until [ -s "{tmp_path}/slow.pid" ]; do sleep 0.02; done\n'
        "for sig in EXIT INT TERM HUP PIPE; do\n"
        '    eval "set -- $(trap -p $sig)"\n'
        "    rc=0\n"
        '    ( eval "$3" ) || rc=$?\n'
        '    [ -d "$STEPS_DIR" ] && [ ! -e "$STEPS_DIR/interrupted" ] &&\n'
        '        kill -0 "${STEPS_PIDS[0]}" && echo "$sig $rc"\n'
        "done\n"
        "exit 0\n",
    )
    assert proc.stdout is not None
    assert _ends(tmp_path, proc) == 0
    assert proc.stdout.read().decode().splitlines() == [
        "EXIT 0",
        "INT 130",
        "TERM 143",
        "HUP 129",
        "PIPE 141",
    ]
    assert (tmp_path / "err").read_text() == ""


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_group_signal_waits_for_a_step_that_is_cleaning_up(
    tmp_path, signum
):
    # `timeout 600 ./ci.sh`: every process gets the signal at once. The
    # SIGINT the script sends next is ignored by this cleanup.
    # Short sleeps: one long one can miss the signal (Trac #371).
    stub = (
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\n"
        "def stop(*_):\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "    sys.exit(1)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "signal.signal(signal.SIGHUP, stop)\n"
        "try:\n"
        f"    with open({str(tmp_path / 'pytest.pid')!r}, 'w') as f:\n"
        "        print(os.getpid(), file=f)\n"
        "    for _ in range(1200):\n"
        "        time.sleep(0.05)\n"
        "finally:\n"
        "    time.sleep(0.5)\n"
        f"    open({str(tmp_path / 'cleaned')!r}, 'w').close()\n"
    )
    env = _layout(tmp_path)
    (tmp_path / "bin" / "pytest").write_text(stub)
    _interrupt(
        tmp_path, env, signum, [tmp_path / "pytest.pid"], group=True
    )
    assert (tmp_path / "cleaned").exists(), "cleanup was cut off"


@pytest.mark.skipif(
    shutil.which("pgrep") is None, reason="pgrep is not on PATH"
)
@pytest.mark.parametrize(
    "signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]
)
def test_a_group_signal_prints_no_fail_line(tmp_path, signum):
    # The step dies at once, maybe before the script has seen its own
    # signal; _interrupt checks that nothing reads as a failed check.
    env = _layout(
        tmp_path,
        bodies={
            "pytest": (
                f'echo $$ >"{tmp_path}/pytest.pid"\nexec sleep 60\n'
            )
        },
    )
    _interrupt(
        tmp_path, env, signum, [tmp_path / "pytest.pid"], group=True
    )


@pytest.mark.parametrize(
    "preset, expected",
    [({}, "100"), ({"STEPS_GRACE": "5", "STEPS_INT_WAIT": "5"}, "5")],
)
def test_ci_sh_keeps_the_default_waits(tmp_path, preset, expected):
    assert BASH is not None
    result = subprocess.run(
        [BASH, "-x", str(REPO / "ci.sh")],
        cwd=tmp_path,
        env={**_layout(tmp_path), **preset},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    for name in ("STEPS_GRACE", "STEPS_INT_WAIT"):
        set_to = re.findall(rf"^\++ {name}=(\d+)$", result.stderr, re.M)
        assert set_to[-1] == expected, (name, set_to)


def test_xdist_reports_an_unimportable_module_as_a_failure(tmp_path):
    # Under xdist pytest exits 1 for it (without xdist, 2 with "errors
    # during collection"), so the worker run needs no special mapping,
    # and the other modules still run.
    (tmp_path / "test_broken.py").write_text("import no_such_module\n")
    (tmp_path / "test_good.py").write_text("def test_ok():\n    pass\n")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("PYTEST_XDIST") and k != "PYTEST_ADDOPTS"
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "2",
            "-p",
            "no:cacheprovider",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert "1 passed, 1 error" in result.stdout
