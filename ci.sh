#!/bin/bash
# Local CI — mirrors GitHub Actions checks: the same constraints
# (constraints/deploy.txt) and Python (.python-version), verified first
# by the Environment step. Run before pushing to catch issues locally
#
# This script is hermetic on purpose: no credentials, no daemon, no network,
# so it can only fail for reasons belonging to the change under test. The
# live suite is therefore NOT run here — use ci-live.sh for that half
# (ticket #81).
#
# The Environment step runs first and alone; if it fails nothing else
# starts. Then ruff (check and format), pyright, pytest and build.sh run
# side by side (Trac #366, scripts/ci_steps.sh), all to the end: each
# prints one PASS or FAIL line when it ends, and each failing one's output
# is then shown whole and its step named. CI_WORKERS sets the number of
# pytest worker processes (default: half the CPUs, at least 2; 0: none).
#
# Exit codes (Trac #279), whatever code the failing step itself exited with:
#   0  every check passed.
#   1  a check ran and FAILED -- fix the change: ruff or pyright found
#      something (their exit 1), a test failed or a test module did not
#      import (pytest's 1, or its 2 reporting errors during collection), or
#      build.sh failed. This stands even when another step could not run.
#   2  the checks could NOT run -- fix the environment: a tool is not on
#      PATH, check_env.py refused the venv, ruff or pyright stopped on an
#      error of their own (2 and up), pytest stopped with no verdict (any
#      other 2, or 3 to 5: interrupted, internal error, usage error, nothing
#      collected), build.sh could not run a build or hit "command not found"
#      (127, its code for this state; any other, bash's 2 for a syntax
#      error included, is a failure), CI_WORKERS is not a number, or the
#      run was interrupted.
set -e

# Before anything else: every tool this script calls must be on PATH (pip
# and pyinstaller are build.sh's). A shell without the venv would otherwise
# die deep inside with "command not found" (127), which reads like a broken
# change. GitHub's runner has no .venv, so the fix is a PATH one, not a path
# to .venv/bin. The fix repeats this run's arguments, quoted.
missing=""
for tool in python ruff pyright pytest pip pyinstaller; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        missing="${missing:+$missing, }$tool"
    fi
done
if [ -n "$missing" ]; then
    rerun="./ci.sh"
    if [ "$#" -gt 0 ]; then
        rerun="$rerun $(printf '%q ' "$@")"
        rerun="${rerun% }"
    fi
    echo "ci.sh: not on PATH: $missing. Fix: PATH=<checkout>/.venv/bin:\$PATH $rerun" >&2
    exit 2
fi

# shellcheck source=scripts/ci_steps.sh
. "$(dirname "${BASH_SOURCE[0]}")/scripts/ci_steps.sh"
steps_init ci.sh
steps_workers

echo "=== Environment ==="
# Refuses a stale or drifted venv, so a local pass means GitHub (same
# constraints, same Python) passes (Trac #262).
step_start env environment python scripts/check_env.py
# Alone and fatal: no other check means anything in a drifted venv.
steps_wait

echo ""
echo "=== Lint, type check, unit tests, build (side by side) ==="
step_start ruff "ruff check" ruff check src/ tests/ scripts/ plugins/
step_start ruff "ruff format" ruff format --check src/ tests/ scripts/ plugins/

# src/ and scripts/, zero errors (Trac #236, #279, #354): pyright exits
# non-zero on any error, so there is no baseline to keep.
# --pythonpath names the interpreter that has the dependencies (the venv
# first on PATH here, setup-python's in Actions). pyrightconfig.json does
# set venvPath/venv, to ".venv" in the checkout, but that is only the
# fallback for a bare `pyright` run: --pythonpath overrides it, so a
# checkout without a .venv (a worktree, GitHub's runner) works, and pyright
# only prints "venv .venv subdirectory not found". The ignore-warnings
# variable stops the pip wrapper's newer-version check calling PyPI, which
# this script must not need.
step_start pyright pyright env PYRIGHT_PYTHON_IGNORE_WARNINGS=1 pyright --pythonpath "$(command -v python)" src/ scripts/

# Unit tests run with no credentials, like GitHub Actions.
# Two channels, both closed. conftest.py disables .env loading process-wide
# without --run-live (bootstrap_config() reads .env itself, so skipping only
# conftest's own load leaves the live tests fed); the scrub here covers the
# other one, an operator who exported TRAC_* in their shell. An offline test
# that needs credentials must fail here, where it is cheap, not on Actions
# two merges later (#85). PYTHON_DOTENV_DISABLED is belt and braces, and
# states the invariant where a reader of this script can see it.
step_start pytest pytest env -u TRAC_URL -u TRAC_USERNAME -u TRAC_PASSWORD -u TRAC_INSECURE \
    PYTHON_DOTENV_DISABLED=1 pytest tests/ -n "$CI_WORKERS"

step_start build build bash build.sh
steps_wait

echo ""
echo "=== All checks passed ==="
