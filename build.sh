#!/bin/bash
# Build standalone binaries for trac-mcp-server and trac-convert using PyInstaller
#
# Exit codes: 0 built and verified, 127 could not run a build ("command not
# found") or interrupted, anything else failed. ci.sh reads them so.

set -e

echo "==================================================================="
echo "  Building standalone binaries: trac-mcp-server + trac-convert"
echo "==================================================================="
echo ""

# --- Pre-flight checks --------------------------------------------------------

if ! python -c "import PyInstaller" 2>/dev/null; then
    echo "ERROR: PyInstaller is not installed in this Python ($(command -v python))." >&2
    echo "Install the dev dependencies, then run build.sh again:" >&2
    echo "  .venv/bin/pip install -e \".[dev]\" -c constraints/deploy.txt" >&2
    exit 1
fi

# shellcheck source=scripts/ci_steps.sh
. "$(dirname "${BASH_SOURCE[0]}")/scripts/ci_steps.sh"

# --- Clean previous builds ----------------------------------------------------

echo "Cleaning previous build artifacts..."
rm -rf build/ dist/ *.spec
# Made here, so the two builds do not race to create them.
mkdir -p build dist

steps_init build.sh 127

# --- Hidden imports -----------------------------------------------------------

# PyInstaller follows static imports on its own. Name here only what the
# code reaches by a string or a try/except import, which its analysis
# misses (measured in Trac /trac_mcp_server #284: the binaries' module
# sets are unchanged by dropping every entry the analysis finds anyway).
HIDDEN_IMPORTS=(
    # uvicorn.config imports its loop, protocol and lifespan implementations
    # by name (importlib.import_module on "auto"/"on" strings).
    uvicorn.loops.auto
    uvicorn.protocols.http.auto
    uvicorn.protocols.http.h11_impl
    uvicorn.protocols.websockets.auto
    uvicorn.lifespan.on
    # html_to_markdown: markdownify parses through bs4's lxml builder, which
    # bs4 registers in a try/except import.
    bs4.builder._lxml
)

# Build hidden-import flags
SERVER_IMPORT_FLAGS=""
for mod in "${HIDDEN_IMPORTS[@]}"; do
    SERVER_IMPORT_FLAGS="$SERVER_IMPORT_FLAGS --hidden-import $mod"
done

# trac-convert needs nothing extra: pyperclip is imported statically.
CONVERT_IMPORT_FLAGS=$SERVER_IMPORT_FLAGS

# --- Release stamp ------------------------------------------------------------
# A PyInstaller binary never runs setup.py's build step, so it has no
# trac_mcp_server/_release.py. Bundle the sha as a data file instead;
# version.release_sha() reads it from sys._MEIPASS (Trac /trac_mcp_server
# #230). The sha comes from setup.py's own function so the binary and the
# wheel agree. Nothing is written into src/.

RELEASE_SHA=$(python -c 'import sys; from pathlib import Path; sys.path.insert(0, "."); import setup; print(setup.release_sha(Path(".").resolve()) or "")')

# Under the library's temp directory, which its EXIT trap removes.
STAMP_DIR="$STEPS_DIR/stamp"
mkdir "$STAMP_DIR"

STAMP_FLAGS=()
if [ -n "$RELEASE_SHA" ]; then
    printf '%s\n' "$RELEASE_SHA" > "$STAMP_DIR/trac_mcp_server_RELEASE_SHA"
    STAMP_FLAGS=(--add-data "$STAMP_DIR/trac_mcp_server_RELEASE_SHA:.")
    echo "Release stamp: $RELEASE_SHA"
else
    echo "No release stamp (not a git checkout with a commit): the binaries will report \"commit unknown\"."
fi

# --- Skill files --------------------------------------------------------------
# trac-mcp-server reads its skills from trac_mcp_server/skills/ at import
# (Trac /trac_mcp_server #340), so a binary without them fails the
# --version smoke below. trac-convert serves nothing.

SKILL_FLAGS=(--add-data "$PWD/src/trac_mcp_server/skills:trac_mcp_server/skills")

# --- Build --------------------------------------------------------------------
# The two builds run side by side (Trac /trac_mcp_server #366), each with its
# own work, spec and PyInstaller config directory: `--clean` empties the
# config directory's cache, which the other build may be using. Paths are
# absolute because PyInstaller resolves them against the spec directory.

start_build() {
    local name=$1 entry=$2
    shift 2
    step_start pyinstaller "pyinstaller $name" \
        env PYINSTALLER_CONFIG_DIR="$PWD/build/$name/cache" \
        pyinstaller \
        --onefile \
        --console \
        --name "$name" \
        --workpath "$PWD/build/$name/work" \
        --specpath "$PWD/build/$name" \
        --paths "$PWD/src" \
        "${STAMP_FLAGS[@]}" \
        "$@" \
        --exclude-module logfire \
        --clean \
        "$PWD/$entry"
}

echo "Running PyInstaller for trac-mcp-server and trac-convert..."
start_build trac-mcp-server src/trac_mcp_server/mcp/__main__.py \
    "${SKILL_FLAGS[@]}" $SERVER_IMPORT_FLAGS
start_build trac-convert src/trac_mcp_server/cli/__main__.py \
    $CONVERT_IMPORT_FLAGS
steps_wait

# --- Verify -------------------------------------------------------------------

verify_binary() {
    local name=$1
    local path
    if [ -f "dist/$name" ]; then
        path="dist/$name"
    elif [ -f "dist/$name.exe" ]; then
        path="dist/$name.exe"
    else
        echo "ERROR: dist/$name (or .exe) not found after build!"
        return 1
    fi
    echo ""
    echo "  $name → $path ($(du -h $path | cut -f1))"
    local smoke
    # 1 whatever the binary exits: ci.sh reads a 127 from this script
    # as "could not run", but a binary that does not start is a broken change.
    local rc=0
    smoke=$(./$path --version) || rc=$?
    if [ "$rc" -ne 0 ]; then
        echo "ERROR: $name --version exited $rc: $smoke"
        return 1
    fi
    echo "  Smoke: $smoke"
    # A stamp was bundled, so the binary must name that commit: a binary
    # that says "commit unknown", or another commit, lost or mangled it.
    # Fail the build rather than ship an unattributable binary. Windows
    # (.exe) builds are not exercised (CI is Linux-only), so there a
    # stamp that did not land is a warning.
    if [ -n "$RELEASE_SHA" ] && [[ "$smoke" != *"+g${RELEASE_SHA:0:12}"* ]]; then
        if [[ "$path" == *.exe ]]; then
            echo "WARNING: $name does not report the stamped commit ${RELEASE_SHA:0:12} (Windows builds are not verified)"
            return 0
        fi
        echo "ERROR: $name does not report the stamped commit: expected +g${RELEASE_SHA:0:12} (from $RELEASE_SHA)"
        return 1
    fi
}

verify_binary trac-mcp-server
verify_binary trac-convert

echo ""
echo "==================================================================="
echo "  Build successful!"
echo "==================================================================="
echo ""
echo "Build complete. Binaries in dist/."
