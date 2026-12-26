# shellcheck shell=bash
# Run a script's steps side by side and keep the three-state exit code
# (Trac /trac_mcp_server #279, #366). Sourced by ci.sh, ci-live.sh and
# build.sh, which run under `set -e`. Needs coreutils, grep and pgrep.
#
#   steps_init PROG [CODE]           before anything else here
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
# The script exits 0 (passed), 1 (a check failed: fix the change) or CODE
# (could not run: fix the environment). CODE is 2 unless steps_init is
# given another. KIND maps a step's exit code to these:
#   env            any non-zero -> CODE
#   ruff, pyright  1 -> 1; anything else -> CODE
#   pytest         1 -> 1; 2 -> 1 when its output reports errors during
#                  collection, else CODE; anything else -> CODE. Under
#                  xdist a module that does not import is exit 1; without
#                  it (-n 0, or no -n) it is 2 with that line.
#   build          (build.sh, which says "could not run" with 127: its 2
#                  is also what bash exits with for a syntax error)
#                  127 -> CODE; anything else -> 1
#   pyinstaller    127 -> CODE; anything else -> 1
#
# No step outlives the script: on INT, TERM, HUP, PIPE and on any exit,
# _steps_stop ends what is still running.

# The temp directory holds the logs; callers may put their own files in
# it, and must not set an EXIT trap, which would replace this one.
steps_init() {
    STEPS_PROG="$1"
    STEPS_CODE="${2:-2}"
    # How long _steps_stop waits at each stage, in tenths of a second.
    STEPS_GRACE="${STEPS_GRACE:-100}"
    STEPS_INT_WAIT="${STEPS_INT_WAIT:-100}"
    STEPS_TERM_WAIT="${STEPS_TERM_WAIT:-30}"
    STEPS_KINDS=()
    STEPS_LABELS=()
    STEPS_CMDS=()
    STEPS_SHOW=()
    STEPS_PIDS=()
    STEPS_WAITED=0
    if ! STEPS_DIR="$(mktemp -d)"; then
        echo "$STEPS_PROG: cannot create a temp directory: fix the environment" >&2
        exit "$STEPS_CODE"
    fi
    # A forked step has these traps until it sets its own, and a signal to
    # the process group can reach it there: only the script's own process
    # may stop steps or remove the temp directory. Read BASHPID by an
    # assignment: inside [ ], bash 5.2 can give a forked step the parent's.
    STEPS_PID="$BASHPID"
    trap 'STEPS_ME=$BASHPID; if [ "$STEPS_ME" = "$STEPS_PID" ]; then _steps_stop; rm -rf "$STEPS_DIR" || true; fi' EXIT
    trap '_steps_interrupted 2 grace' INT
    trap '_steps_interrupted 15' TERM
    trap '_steps_interrupted 1' HUP
    trap '_steps_interrupted 13' PIPE
}

# The pids of the tree under $1, children before their parent.
_steps_tree() {
    local child
    for child in $(pgrep -P "$1" 2>/dev/null); do
        _steps_tree "$child"
    done
    echo "$1"
}

# Sets STEPS_LEFT to the pids of the running jobs, of those it already
# held that are still alive, and of everything under either, each once
# (a second SIGINT would cut a cleanup short). Held ones are kept because
# what a job leaves behind when it dies is no longer under any job.
_steps_collect() {
    local root pid list=" "
    for root in $(jobs -rp) $STEPS_LEFT; do
        kill -0 "$root" 2>/dev/null || continue
        for pid in $(_steps_tree "$root"); do
            case "$list" in
                *" $pid "*) ;;
                *) list="$list$pid " ;;
            esac
        done
    done
    STEPS_LEFT="$list"
}

# Waits, $1 tenths of a second at most, until all of STEPS_LEFT is gone.
_steps_gone() {
    local tries=0 pid alive
    while :; do
        alive=0
        for pid in $STEPS_LEFT; do
            if kill -0 "$pid" 2>/dev/null; then
                alive=1
                break
            fi
        done
        if [ "$alive" -eq 0 ]; then
            return 0
        fi
        if [ "$tries" -ge "$1" ]; then
            return 1
        fi
        tries=$((tries + 1))
        sleep 0.1
    done
}

# Stop every running step with all it started: SIGINT first, so that
# pytest runs its `finally` blocks and fixture teardown (a live run
# removes what it made on Trac), then TERM, then KILL. With an argument,
# first wait without sending anything. No `set -m`: a caller that kills
# this script's process group must still reach every child.
_steps_stop() {
    if [ -z "$(jobs -rp)" ]; then
        return 0
    fi
    trap '' INT TERM HUP PIPE
    # Keeps a step that sees its command die from reporting a FAIL.
    : >"$STEPS_DIR/interrupted" || true
    STEPS_LEFT=""
    if [ -n "${1-}" ]; then
        _steps_collect
        if _steps_gone "$STEPS_GRACE"; then
            return 0
        fi
    fi
    local stage pid
    for stage in "INT $STEPS_INT_WAIT" "TERM $STEPS_TERM_WAIT" "KILL $STEPS_TERM_WAIT"; do
        _steps_collect
        # Or bash reports each killed job on stderr, at a moment of its own.
        # STEPS_LEFT still holds their pids.
        if [ "${stage% *}" = KILL ]; then
            disown -a || true
        fi
        for pid in $STEPS_LEFT; do
            kill -s "${stage% *}" "$pid" 2>/dev/null || true
        done
        if _steps_gone "${stage#* }"; then
            break
        fi
    done
    return 0
}

# The trap for a signal: an interrupted run has checked nothing. INT gets
# the grace: a Ctrl-C in a terminal has already gone to the whole process
# group, and a second SIGINT would break into the very cleanup we wait
# for. If only the script got the signal, the grace runs out and the
# steps get theirs. $1 is the signal's number.
_steps_interrupted() {
    # In a forked step nothing has started yet: just die of the signal.
    local me
    me=$BASHPID
    if [ "$me" != "$STEPS_PID" ]; then
        exit $((128 + $1))
    fi
    trap '' INT TERM HUP PIPE
    _steps_stop "${2-}"
    echo "$STEPS_PROG: interrupted, this run gives no verdict" >&2 || true
    exit "$STEPS_CODE"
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
            exit "$STEPS_CODE"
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
    # The wrapper must live as long as its command, or _steps_stop cannot
    # see it when a signal reaches the whole process group. A trap, not an
    # ignore, so that the command itself still gets the default action.
    # It notes the signal: the wrapper may get here before the script has
    # written its marker, and a command that died of it is not a FAIL.
    local label="$1" log="$2" rc=0 start="$SECONDS" last signalled=""
    trap 'signalled=1' INT TERM HUP
    shift 2
    # Braces: bash's own notice of a command that dies of a signal
    # ("Killed", "Segmentation fault") goes to the log too.
    { "$@"; } >"$log" 2>&1 || rc=$?
    if [ -n "$signalled" ] || [ -e "$STEPS_DIR/interrupted" ]; then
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

# For a step of KIND $1 that exited $2 (not 0) and logged to $3: 1 if a
# check failed, 2 if it could not run (the caller turns that into CODE).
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
        build) if [ "$rc" -eq 127 ]; then echo 2; else echo 1; fi ;;
        pyinstaller) if [ "$rc" -eq 127 ]; then echo 2; else echo 1; fi ;;
    esac
}

# Wait, in start order, for the steps started since the last call, and
# return the verdict. A failed check (1) stands whatever else could not
# run (CODE): the change needs fixing however the environment is, and both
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
                verdict="$STEPS_CODE"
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
