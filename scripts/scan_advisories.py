#!/usr/bin/env python3
"""Scan our pin files for published advisories (Trac #346).

Runs ``osv-scanner`` once over ``constraints/deploy.txt`` and
``plugins/tracrpc_comment/constraints.txt``, or over the files given. It
exists because the scanner skips a line it cannot parse without a word
(exit 0, one package fewer): every pin file is read here too, and a pin
the scanner does not say it read is a failed scan, not a clean one.

An advisory is accepted with a reason in an ``osv-scanner.toml`` beside
the pin file, which the scanner applies to that directory's file only.
An ignore that matches nothing is printed as a ``NOTE:``.

Exit codes: 0 clean, 1 at least one advisory that is not accepted, 2
cannot run (the scanner is missing, times out, exits other than 0 or 1,
prints something other than the expected JSON or contradicts its exit
code; a pin file is unreadable, has no pins, has a line that is not
``name==version``, or has a pin the scanner did not read; or an
unexpected error). Cannot run wins over found.

Under GitHub Actions (``GITHUB_ACTIONS=true``) a red result also prints
one ``::error`` annotation, titled by which of the two it is.

Usage:

    python scripts/scan_advisories.py [--scanner PATH] [FILE ...]
"""

import argparse
import json
import os
import re
import subprocess
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_FILES = (
    REPO / "constraints/deploy.txt",
    REPO / "plugins/tracrpc_comment/constraints.txt",
)
TIMEOUT = 300
STDERR_TAIL = 20
TITLES = {1: "Advisory found", 2: "Scan could not run"}

_PIN = re.compile(
    r"(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"\s*==\s*(?P<version>[A-Za-z0-9][A-Za-z0-9._+!-]*)"
)
_UNUSED = re.compile(r"(?P<path>.+) has unused ignores:")

Pin = tuple[str, str]
# What the scanner read for one source path: {pin: [advisory id groups]}
Read = dict[Pin, list[list[str]]]


class CannotRun(Exception):
    """The scan gives no answer (exit 2)."""


def norm(name: str) -> str:
    """PEP 503 name normalisation."""
    return re.sub(r"[-_.]+", "-", name).lower()


def label(path: Path) -> str:
    """``path`` relative to the repository when it is inside it."""
    if path.is_relative_to(REPO):
        return str(path.relative_to(REPO))
    return str(path)


def read_pins(path: Path) -> tuple[list[Pin], list[str]]:
    """``([(normalised name, version)], [problems])`` of a pin file."""
    name = label(path)
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError) as e:
        return [], [f"{name}: cannot read: {e}"]
    pins: list[Pin] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = re.split(r"(?:^|\s)#", raw, maxsplit=1)[0].strip()
        if not line:
            continue
        match = _PIN.fullmatch(line)
        if match is None:
            problems.append(
                f"{name}:{number}: not an exact name==version pin: "
                f"{line!r}"
            )
        else:
            pins.append((norm(match["name"]), match["version"]))
    if not pins:
        problems.append(f"{name}: no pins")
    return pins, problems


def run_scanner(
    scanner: str, files: Sequence[Path]
) -> subprocess.CompletedProcess[str]:
    command = [
        scanner,
        "scan",
        "source",
        "--no-resolve",
        "--all-packages",
        "--format",
        "json",
    ]
    for path in files:
        command += ["-L", f"requirements.txt:{path}"]
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired as e:
        raise CannotRun(
            f"the scanner timed out after {TIMEOUT} s"
        ) from e
    except OSError as e:
        raise CannotRun(f"cannot start the scanner: {e}") from e


def parse_report(stdout: str) -> dict[Path, Read]:
    """``{resolved source path: what was read}`` from the JSON."""
    found: dict[Path, Read] = {}
    try:
        for result in json.loads(stdout)["results"]:
            source = Path(result["source"]["path"]).resolve()
            read = found.setdefault(source, {})
            for entry in result["packages"]:
                package = entry["package"]
                pin = (norm(package["name"]), str(package["version"]))
                groups = read.setdefault(pin, [])
                for group in entry.get("groups") or []:
                    ids = [str(i) for i in group["ids"]]
                    if not ids:
                        raise ValueError("an advisory with no id")
                    groups.append(ids)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise CannotRun(
            "the scanner's output is not the expected JSON: "
            f"{type(e).__name__}: {e}"
        ) from e
    return found


def unused_ignores(stderr: str) -> list[str]:
    """One line per toml file the scanner reports unused ignores for."""
    notes: list[tuple[str, list[str]]] = []
    ids: list[str] | None = None
    for line in stderr.splitlines():
        header = _UNUSED.fullmatch(line.strip())
        if header:
            ids = []
            notes.append((header["path"], ids))
        elif ids is not None and line.startswith(" - "):
            ids.append(line[3:].strip())
        else:
            ids = None
    return [
        f"NOTE: {path} has unused ignores: {', '.join(found)}"
        for path, found in notes
    ]


def escape(text: str) -> str:
    """Escape a GitHub workflow-command message."""
    return (
        text.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
    )


def annotate(code: int, lines: Sequence[str]) -> None:
    if code and os.environ.get("GITHUB_ACTIONS") == "true":
        message = escape("\n".join(lines))
        print(f"::error title={TITLES[code]}::{message}")


def scan(scanner: str, files: Sequence[Path]) -> int:
    pins: dict[Path, list[Pin]] = {}
    problems: list[str] = []
    for path in files:
        pins[path], bad = read_pins(path)
        problems += bad

    advisories: list[str] = []
    notes: list[str] = []
    stderr = ""
    try:
        done = run_scanner(scanner, files)
        stderr = done.stderr
        if done.returncode not in (0, 1):
            raise CannotRun(f"the scanner exited {done.returncode}")
        report = parse_report(done.stdout)
        # Only after a scan: a failed one calls every ignore unused.
        notes = unused_ignores(stderr)
        for path in files:
            read = report.pop(path, {})
            missing = sorted(set(pins[path]) - set(read))
            if missing:
                named = ", ".join(f"{n}=={v}" for n, v in missing)
                problems.append(
                    f"{label(path)}: the scanner did not read {named}"
                )
            for (name, version), groups in read.items():
                for ids in groups:
                    advisories.append(
                        f"{label(path)}: {name} {version}: "
                        f"{', '.join(ids)} "
                        f"https://osv.dev/vulnerability/{ids[0]}"
                    )
        if report:
            problems.append(
                "the scanner reported a file it was not given: "
                + ", ".join(str(p) for p in report)
            )
        if done.returncode == 1 and not advisories:
            problems.append(
                "the scanner exited 1 but reported no advisory"
            )
        if done.returncode == 0 and advisories:
            problems.append(
                "the scanner exited 0 but reported an advisory"
            )
    except CannotRun as e:
        problems.append(str(e))

    count = sum(len(found) for found in pins.values())
    scope = f"{count} pins in {', '.join(label(p) for p in files)}"
    for line in [*advisories, *notes]:
        print(line)
    if problems:
        code = 2
        details = [f"cannot run: {p}" for p in problems]
        tail = stderr.splitlines()[-STDERR_TAIL:]
        if tail:
            details += ["scanner stderr (tail):"]
            details += [f"  {line}" for line in tail]
        for line in details:
            print(line)
        closing = f"CANNOT RUN: {scope}"
    elif advisories:
        code = 1
        details = advisories
        noun = "advisory" if len(advisories) == 1 else "advisories"
        closing = (
            f"FOUND: {len(advisories)} {noun}; {scope}. To fix, bump "
            "the pin, or accept the advisory with a reason in an "
            "osv-scanner.toml beside the pin file."
        )
    else:
        code = 0
        details = []
        closing = f"CLEAN: {scope}"
    annotate(code, [closing, *details])
    print(closing)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="*", type=Path, metavar="FILE")
    parser.add_argument("--scanner", default="osv-scanner")
    args = parser.parse_args(argv)
    try:
        files = [p.resolve() for p in args.files or DEFAULT_FILES]
        return scan(args.scanner, files)
    except Exception as e:
        # A traceback would exit 1, which means "advisory found".
        traceback.print_exc()
        closing = f"CANNOT RUN: unexpected {type(e).__name__}: {e}"
        annotate(2, [closing])
        print(closing)
        return 2


if __name__ == "__main__":
    sys.exit(main())
