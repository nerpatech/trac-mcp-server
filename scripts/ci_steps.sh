# shellcheck shell=bash
# Run a script's steps side by side and keep the three-state exit code
# (Trac /trac_mcp_server #279, #366). Sourced by ci.sh, ci-live.sh and
# build.sh, which run under `set -e`. Needs coreutils, grep and pgrep.
#
#   steps_init PROG                  before anything else here
#   steps_workers                    sets CI_WORKERS
#   step_start [--show] KIND LABEL CMD...
#   steps_wait                       exits with the verdict if not 0
#   steps_result                     the same, but returns the verdict
#
# A step's output goes to its own log. When it ends, one line says PASS
# (with the log's last line) or FAIL; steps_wait then shows each failing
# step's log whole, and with --show a passing one's too. Every step runs
# to the end, whatever another one does.
#
# KIND maps a step's exit code to the script's (0 passed, 1 a check
# failed: fix the change, 2 could not run: fix the environment):
#   env            any non-zero -> 2
#   ruff, pyright  1 -> 1; anything else -> 2
#   pytest         1 -> 1; 2 -> 1 when its output reports errors during
#                  collection, else 2; anything else -> 2. Under xdist a
#                  module that does not import is exit 1; without it
#                  (-n 0, or no -n) it is 2 with that line.
#   build          (build.sh, whose own 2 is this library's verdict)
#                  127 or 2 -> 2; anything else -> 1
#   pyinstaller    127 -> 2; anything else -> 1

# The temp directory holds the logs; callers may put their own files in
# it, and must not set an EXIT trap, which would replace this one.
steps_init() {
    STEPS_PROG="$1"
    STEPS_KINDS=()
    STEPS_LABELS=()
    STEPS_CMDS=()
    STEPS_SHOW=()
    STEPS_PIDS=()
    STEPS_WAITED=0
    if ! STEPS_DIR="$(mktemp -d)"; then
        echo "$STEPS_PROG: cannot create a temp directory: fix the environment" >&2
        exit 2
    fi
    trap 'rm -rf "$STEPS_DIR"' EXIT
    trap _steps_interrupted INT TERM HUP
}

# The pids of the tree under $1, children before their parent.
_steps_tree() {
    local child
    for child in $(pgrep -P "$1" 2>/dev/null); do
        _steps_tree "$child"
    done
    echo "$1"
}

# Stop every step with all it started, wait (10 s at most) until they are
# gone, and exit 2: an interrupted run has checked nothing. TERM, because
# an asynchronous command may have been started with SIGINT ignored. No
# `set -m`: a caller that kills this script's process group must still
# reach every child.
_steps_interrupted() {
    trap '' INT TERM HUP
    # Keeps a step that sees its command die from reporting a FAIL.
    : >"$STEPS_DIR/interrupted" || true
    local job pid tries=0
    local pids=()
    for job in $(jobs -p); do
        for pid in $(_steps_tree "$job"); do
            kill -TERM "$pid" 2>/dev/null || true
            pids+=("$pid")
        done
    done
    for pid in "${pids[@]}"; do
        while kill -0 "$pid" 2>/dev/null && [ "$tries" -lt 100 ]; do
            tries=$((tries + 1))
            sleep 0.1
        done
    done
    echo "$STEPS_PROG: interrupted, this run gives no verdict" >&2
    exit 2
}

# Sets CI_WORKERS, the number of pytest worker processes (0: none, as in
# xdist). Half the CPUs by default, at least 2: a desktop must stay usable
# while the checks run. More workers than cores still helps, because many
# tests wait: the offline tests alone, on 8 cores, took 142 s on 4
# workers, 87 s on 8, 76 s on 16, and 7 min on one core.
steps_workers() {
    if [ -n "${CI_WORKERS+set}" ]; then
        if ! [[ "$CI_WORKERS" =~ ^[0-9]+$ ]]; then
            echo "$STEPS_PROG: CI_WORKERS must be a number of pytest workers, not '$CI_WORKERS'" >&2
            exit 2
        fi
        return 0
    fi
    local cpus
    cpus="$(getconf _NPROCESSORS_ONLN)" || cpus=0
    CI_WORKERS=$((cpus / 2))
    if [ "$CI_WORKERS" -lt 2 ]; then
        CI_WORKERS=2
    fi
}

# In the background: run CMD, then say in one line how it ended.
_step_run() {
    local label="$1" log="$2" rc=0 start="$SECONDS" last
    shift 2
    "$@" >"$log" 2>&1 || rc=$?
    if [ -e "$STEPS_DIR/interrupted" ]; then
        return "$rc"
    fi
    if [ "$rc" -eq 0 ]; then
        last="$(grep -av '^[[:space:]]*$' "$log" | tail -n 1)" || true
        echo "PASS $label ($((SECONDS - start)) s): $last"
    else
        echo "FAIL $label ($((SECONDS - start)) s): exit $rc"
    fi
    return "$rc"
}

step_start() {
    local show=0
    if [ "$1" = --show ]; then
        show=1
        shift
    fi
    local kind="$1" label="$2" i="${#STEPS_PIDS[@]}"
    shift 2
    STEPS_KINDS[i]="$kind"
    STEPS_LABELS[i]="$label"
    STEPS_CMDS[i]="$*"
    STEPS_SHOW[i]="$show"
    _step_run "$label" "$STEPS_DIR/$i.log" "$@" </dev/null &
    STEPS_PIDS[i]=$!
}

# The script's exit code for a step of KIND $1 that exited $2 (not 0) and
# logged to $3.
_step_verdict() {
    local kind="$1" rc="$2" log="$3"
    case "$kind" in
        env) echo 2 ;;
        ruff | pyright) if [ "$rc" -eq 1 ]; then echo 1; else echo 2; fi ;;
        pytest)
            if [ "$rc" -eq 1 ]; then
                echo 1
            elif [ "$rc" -eq 2 ] && grep -Eq 'errors? during collection' "$log"; then
                echo 1
            else
                echo 2
            fi
            ;;
        build) if [ "$rc" -eq 127 ] || [ "$rc" -eq 2 ]; then echo 2; else echo 1; fi ;;
        pyinstaller) if [ "$rc" -eq 127 ]; then echo 2; else echo 1; fi ;;
    esac
}

# Wait, in start order, for the steps started since the last call, and
# return the verdict. A failed check (1) stands whatever else could not
# run (2): the change needs fixing however the environment is, and both
# are named above the last line.
steps_result() {
    local i rc mapped meaning log verdict=0
    for ((i = STEPS_WAITED; i < ${#STEPS_PIDS[@]}; i++)); do
        rc=0
        wait "${STEPS_PIDS[i]}" || rc=$?
        STEPS_WAITED=$((i + 1))
        log="$STEPS_DIR/$i.log"
        if [ "$rc" -ne 0 ] || [ "${STEPS_SHOW[i]}" -eq 1 ]; then
            echo "--- output of ${STEPS_LABELS[i]} ---"
            cat "$log"
        fi
        if [ "$rc" -eq 0 ]; then
            continue
        fi
        mapped="$(_step_verdict "${STEPS_KINDS[i]}" "$rc" "$log")"
        if [ "$mapped" -eq 1 ]; then
            meaning="a check failed: fix the change"
            verdict=1
        else
            meaning="could not run: fix the environment"
            if [ "$verdict" -eq 0 ]; then
                verdict=2
            fi
        fi
        echo "$STEPS_PROG: step ${STEPS_KINDS[i]} (${STEPS_CMDS[i]}) exited $rc; $meaning" >&2
    done
    if [ "$verdict" -ne 0 ]; then
        echo "$STEPS_PROG: exits $verdict" >&2
    fi
    return "$verdict"
}

steps_wait() {
    steps_result || exit $?
}
