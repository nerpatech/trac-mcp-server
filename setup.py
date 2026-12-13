"""Build hook: stamp the wheel with the git commit it was built from.

pyproject.toml stays the metadata source; this file only adds a
``build_py`` subclass (Trac /trac_mcp_server #170). After the package is
built it writes ``trac_mcp_server/_release.py`` into the BUILD directory
(never ``src/``), containing exactly::

    RELEASE_SHA = "<40 hex>"

with ``-dirty`` appended when a tracked file differs from HEAD or an
untracked file exists (it may ship in the wheel, e.g. a new module under
``src/``). Gitignored files do not count: a build leaves ``build/`` and
``*.egg-info`` behind, both ignored.
``trac_mcp_server.version.release_sha()`` reads it back, and ``/healthz``
reports it, so a deployed daemon can say which commit it runs.

When ``root`` is not a git checkout -- git is missing, the directory is
not itself a git checkout (an sdist, a Docker build context with no
``.git``), or the checkout has no commit -- the stamp may instead come
from the environment variable ``TRAC_MCP_RELEASE_SHA``
(``docker build --build-arg RELEASE_SHA=...``): 40 lowercase hex,
optionally followed by ``-dirty``. A real checkout always wins over the
variable, and one where git fails midway is not "not a checkout", so it
never falls back.

When the commit cannot be determined -- git fails in a checkout, or none
of the above yields a sha -- no stamp is written and any stamp already in the build
directory is deleted: a stale copy left by an earlier build in the same
``build/`` would otherwise ship a wrong sha, and one line on stderr says why. An editable
install is never stamped. Git runs with every ``GIT_*`` variable
dropped from its environment.

``setup()`` runs only under ``__name__ == "__main__"``, which is how
``setuptools.build_meta`` executes this file, so the functions can be
imported and tested.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_ENV_SHA = re.compile(r"[0-9a-f]{40}(-dirty)?\Z")

#: The variable a build outside a checkout takes its stamp from.
RELEASE_SHA_ENV = "TRAC_MCP_RELEASE_SHA"

NOT_A_CHECKOUT = "not a git checkout or not this project's toplevel"
GIT_NOT_FOUND = "git not found"
NO_COMMIT = "no commit"

#: The reasons that mean ``root`` is not a git checkout (as opposed to
#: git failing inside one): only these fall back to the environment.
_NOT_A_CHECKOUT_REASONS = (NOT_A_CHECKOUT, GIT_NOT_FOUND, NO_COMMIT)


def _git_env() -> dict[str, str]:
    """The environment git runs in: every ``GIT_*`` variable dropped, so
    a hook or wrapper exporting ``GIT_DIR`` / ``GIT_WORK_TREE`` /
    ``GIT_INDEX_FILE`` cannot make git answer for some other repository.
    ``LC_ALL=C`` keeps the messages matched below in English."""
    env = {
        k: v for k, v in os.environ.items() if not k.startswith("GIT_")
    }
    env["LC_ALL"] = "C"
    return env


def _first_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0] if lines else ""


def _git(root: Path, *args: str) -> tuple[str | None, str]:
    """``(stdout, "")`` of ``git <args>`` run in ``root``; ``(None,
    why)`` if it cannot run or exits non-zero, ``why`` being the reason
    in a few words (git's own first stderr line when it printed one)."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            env=_git_env(),
        )
    except FileNotFoundError:
        return None, GIT_NOT_FOUND
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git failed ({exc})"
    if done.returncode != 0:
        detail = _first_line(done.stderr)
        if "not a git repository" in detail:
            return None, NOT_A_CHECKOUT
        return None, f"git failed ({detail or done.returncode})"
    return done.stdout, ""


def _checkout_sha(root: Path) -> tuple[str | None, str]:
    """``(sha, "")`` from the git checkout at ``root``, or ``(None,
    reason)``."""
    top, why = _git(root, "rev-parse", "--show-toplevel")
    if top is None:
        return None, why
    # A directory inside some OTHER repository (an sdist unpacked under
    # one) answers rev-parse with that repository's HEAD; it is not ours.
    if Path(top.strip()).resolve() != root:
        return None, NOT_A_CHECKOUT
    # -q: a repository with no commit exits 1 and prints nothing
    head, why = _git(root, "rev-parse", "-q", "--verify", "HEAD")
    if head is None:
        if why == "git failed (1)":
            return None, NO_COMMIT
        return None, why
    sha = head.strip()
    if not _SHA.match(sha):
        return None, "git failed (HEAD is not a 40-hex sha)"
    status, why = _git(root, "status", "--porcelain")
    if status is None:
        return None, why
    return (sha + "-dirty" if status.strip() else sha), ""


def release_sha_or_reason(root: Path) -> tuple[str | None, str]:
    """``(sha, "")``, or ``(None, reason)`` when no sha is known.

    ``sha`` is HEAD of the git checkout at ``root``, with ``-dirty``
    appended if a tracked file differs or an untracked, not gitignored
    file exists (it may ship in the wheel). When ``root`` is not a git
    checkout with a commit (see ``_NOT_A_CHECKOUT_REASONS``), the
    environment variable ``TRAC_MCP_RELEASE_SHA`` supplies it instead if
    it is 40 lowercase hex, optionally followed by ``-dirty``; a value
    that is not, gives ``(None, reason)`` naming the variable. Unset or
    empty, the checkout's own reason stands."""
    root = Path(root).resolve()
    sha, reason = _checkout_sha(root)
    if sha is not None or reason not in _NOT_A_CHECKOUT_REASONS:
        return sha, reason
    given = os.environ.get(RELEASE_SHA_ENV, "")
    if not given:
        return None, reason
    if not _ENV_SHA.match(given):
        return None, (
            f"{RELEASE_SHA_ENV} is invalid: want 40 lowercase hex,"
            f" optionally followed by -dirty; {reason}"
        )
    return given, ""


def release_sha(root: Path) -> str | None:
    """HEAD of the checkout at ``root`` (``-dirty`` if it has changes),
    else ``TRAC_MCP_RELEASE_SHA`` when ``root`` is not a git checkout
    and it is valid, else None. See ``release_sha_or_reason``."""
    return release_sha_or_reason(root)[0]


def write_release(build_lib: str | Path, root: Path) -> None:
    """Write (or, if the sha is unknown, remove) the stamp in
    ``build_lib``. An unknown sha is said once on stderr."""
    target = Path(build_lib) / "trac_mcp_server" / "_release.py"
    sha, reason = release_sha_or_reason(root)
    if sha is None:
        target.unlink(missing_ok=True)
        print(
            f"setup.py: no release stamp ({reason}); "
            'the build will report release "unknown"',
            file=sys.stderr,
        )
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f'RELEASE_SHA = "{sha}"\n')


class build_py_with_release(build_py):
    def run(self):
        super().run()
        if getattr(self, "editable_mode", False):
            return
        write_release(self.build_lib, Path(__file__).resolve().parent)


if __name__ == "__main__":
    setup(cmdclass={"build_py": build_py_with_release})
