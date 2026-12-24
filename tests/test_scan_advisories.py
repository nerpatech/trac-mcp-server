"""scripts/scan_advisories.py scans the pin files for advisories (Trac #346).

osv-scanner skips a line it cannot parse without a word (exit 0, one
package fewer), so the script holds what the scanner says it read against
the pin files. Everything here is offline: the scanner is a small fake
executable that reports the pins of the files it is given, with the
advisories, omissions, stderr and exit code each test asks for.

Also here: every accepted advisory in an osv-scanner.toml has a reason,
and the weekly workflow runs the script.
"""

import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "scan_advisories.py"
WORKFLOW = REPO / ".github" / "workflows" / "advisories.yml"
DEFAULTS = (
    "constraints/deploy.txt",
    "plugins/tracrpc_comment/constraints.txt",
)

FAKE = """\
#!{python}
import json, re, sys, time
from pathlib import Path

spec = json.loads(Path(__file__ + ".json").read_text())
Path(__file__ + ".argv").write_text(json.dumps(sys.argv[1:]))
time.sleep(spec.get("sleep", 0))
sys.stderr.write(spec.get("stderr", ""))
if "stdout" in spec:
    sys.stdout.write(spec["stdout"])
    sys.exit(spec["exit"])
results = []
found = False
for arg in sys.argv[1:]:
    if not arg.startswith("requirements.txt:"):
        continue
    path = arg.removeprefix("requirements.txt:")
    packages = []
    text = Path(path).read_text() if Path(path).exists() else ""
    for line in text.splitlines():
        m = re.match(r"([A-Za-z0-9._-]+)==(\\S+)", line)
        if not m:
            continue
        name = re.sub(r"[-_.]+", "-", m[1]).lower()
        if name in spec.get("drop", []):
            continue
        entry = {{"package": {{"name": name, "version": m[2]}}}}
        ids = spec.get("advisories", {{}}).get(name)
        if ids:
            found = True
            entry["groups"] = [{{"ids": group}} for group in ids]
        packages.append(entry)
    results.append({{"source": {{"path": path}}, "packages": packages}})
json.dump({{"results": results}}, sys.stdout)
sys.exit(spec.get("exit", 1 if found else 0))
"""


def _load():
    spec = importlib.util.spec_from_file_location(
        "scan_advisories_under_test", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def scan():
    return _load()


@pytest.fixture(autouse=True)
def _not_in_actions(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def _scanner(tmp_path, **spec):
    path = tmp_path / "fake-scanner"
    path.write_text(FAKE.format(python=sys.executable))
    path.chmod(0o755)
    Path(f"{path}.json").write_text(json.dumps(spec))
    return str(path)


def _pins(tmp_path, name="pins.txt", text="alpha==1.0\nbeta==2.0\n"):
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return str(path)


def _run(scan, capsys, scanner, *files):
    code = scan.main(["--scanner", scanner, *files])
    return code, capsys.readouterr().out


def test_clean(scan, capsys, tmp_path):
    pins = _pins(
        tmp_path,
        text="# header\n\n  # indented\nalpha==1.0  # why\nbeta==2.0\n",
    )
    scanner = _scanner(tmp_path)
    code, out = _run(scan, capsys, scanner, pins)
    assert code == 0
    assert out.splitlines()[-1] == f"CLEAN: 2 pins in {pins}"
    assert "::" not in out
    argv = json.loads(Path(f"{scanner}.argv").read_text())
    assert argv == [
        "scan",
        "source",
        "--no-resolve",
        "--all-packages",
        "--format",
        "json",
        "-L",
        f"requirements.txt:{pins}",
    ]


def test_found_is_attributed_to_its_file(scan, capsys, tmp_path):
    one = _pins(tmp_path, "one.txt", "alpha==1.0\n")
    two = _pins(tmp_path, "two.txt", "beta==2.0\n")
    scanner = _scanner(
        tmp_path,
        advisories={"beta": [["PYSEC-1", "GHSA-a"], ["GHSA-b"]]},
    )
    code, out = _run(scan, capsys, scanner, one, two)
    assert code == 1
    lines = out.splitlines()
    assert lines[:2] == [
        f"{two}: beta 2.0: PYSEC-1, GHSA-a "
        "https://osv.dev/vulnerability/PYSEC-1",
        f"{two}: beta 2.0: GHSA-b https://osv.dev/vulnerability/GHSA-b",
    ]
    assert one not in "\n".join(lines[:2])
    assert lines[-1].startswith(
        f"FOUND: 2 advisories; 2 pins in {one}, {two}"
    )
    assert "bump the pin" in lines[-1]
    assert "osv-scanner.toml" in lines[-1]


def test_names_are_normalized(scan, capsys, tmp_path):
    pins = _pins(tmp_path, text="Typing_Extensions.x==4.0\n")
    code, _ = _run(scan, capsys, _scanner(tmp_path), pins)
    assert code == 0


def test_a_relative_file_matches_the_scanners_absolute_path(
    scan, capsys, tmp_path, monkeypatch
):
    _pins(tmp_path)
    monkeypatch.chdir(tmp_path)
    code, out = _run(scan, capsys, _scanner(tmp_path), "pins.txt")
    assert code == 0, out


def test_a_silently_skipped_pin(scan, capsys, tmp_path):
    pins = _pins(tmp_path)
    scanner = _scanner(tmp_path, drop=["beta"])
    code, out = _run(scan, capsys, scanner, pins)
    assert code == 2
    assert f"{pins}: the scanner did not read beta==2.0" in out
    assert out.splitlines()[-1].startswith("CANNOT RUN: 2 pins in ")


@pytest.mark.parametrize(
    "line",
    ["beta>=2.0", "beta==2.*", "-r other.txt", "beta==2.0; extra"],
)
def test_a_line_that_is_not_a_pin(scan, capsys, tmp_path, line):
    pins = _pins(tmp_path, text=f"alpha==1.0\n{line}\n")
    scanner = _scanner(tmp_path, advisories={"alpha": [["GHSA-a"]]})
    code, out = _run(scan, capsys, scanner, pins)
    assert code == 2
    assert f"{pins}:2: not an exact name==version pin" in out
    # What the scanner did read is still shown.
    assert f"{pins}: alpha 1.0: GHSA-a " in out


def test_a_file_with_no_pins(scan, capsys, tmp_path):
    pins = _pins(tmp_path, text="# nothing\n")
    code, out = _run(scan, capsys, _scanner(tmp_path), pins)
    assert code == 2
    assert f"{pins}: no pins" in out


def test_a_missing_pin_file(scan, capsys, tmp_path):
    scanner = _scanner(tmp_path, exit=127, stdout="")
    code, out = _run(scan, capsys, scanner, str(tmp_path / "no.txt"))
    assert code == 2
    assert "cannot read" in out


def test_a_missing_scanner(scan, capsys, tmp_path):
    code, out = _run(
        scan, capsys, str(tmp_path / "absent"), _pins(tmp_path)
    )
    assert code == 2
    assert "cannot start the scanner" in out


def test_a_timeout(scan, capsys, tmp_path, monkeypatch):
    assert scan.TIMEOUT == 300
    monkeypatch.setattr(scan, "TIMEOUT", 0.2)
    scanner = _scanner(tmp_path, sleep=5)
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert "timed out" in out


@pytest.mark.parametrize("exit_code", [127, 128, 3])
def test_another_exit_code_shows_the_stderr_tail(
    scan, capsys, tmp_path, exit_code
):
    stderr = "".join(f"log line {n}\n" for n in range(100))
    scanner = _scanner(
        tmp_path, exit=exit_code, stdout="", stderr=stderr
    )
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert f"the scanner exited {exit_code}" in out
    assert "log line 99" in out
    assert "log line 0\n" not in out


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not json",
        "[]",
        '{"results": 1}',
        '{"results": [{"source": {}}]}',
    ],
)
@pytest.mark.parametrize("exit_code", [0, 1])
def test_output_that_is_not_the_expected_json(
    scan, capsys, tmp_path, stdout, exit_code
):
    scanner = _scanner(tmp_path, exit=exit_code, stdout=stdout)
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert out.splitlines()[-1].startswith("CANNOT RUN: ")


def test_exit_1_without_an_advisory(scan, capsys, tmp_path):
    scanner = _scanner(tmp_path, exit=1)
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert "exited 1 but reported no advisory" in out


def test_exit_0_with_an_advisory(scan, capsys, tmp_path):
    scanner = _scanner(
        tmp_path, exit=0, advisories={"alpha": [["GHSA-a"]]}
    )
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert "exited 0 but reported an advisory" in out
    assert "alpha 1.0: GHSA-a " in out


def test_an_unexpected_exception_is_not_exit_1(
    scan, capsys, tmp_path, monkeypatch
):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(scan.subprocess, "run", boom)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, out = _run(scan, capsys, "x", _pins(tmp_path))
    assert code == 2
    assert "CANNOT RUN: unexpected RuntimeError: boom" in out
    assert "::error title=Scan could not run::" in out


def test_an_unused_ignore_is_a_note(scan, capsys, tmp_path):
    stderr = (
        "Loaded filter from: /x/osv-scanner.toml\n"
        "/x/osv-scanner.toml has unused ignores:\n"
        " - GHSA-a\n"
        " - GHSA-b\n"
        "something else\n"
    )
    scanner = _scanner(tmp_path, stderr=stderr)
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 0
    assert (
        "NOTE: /x/osv-scanner.toml has unused ignores: GHSA-a, GHSA-b"
        in out.splitlines()
    )


def test_a_failed_scan_reports_no_unused_ignore(scan, capsys, tmp_path):
    # With no network the scanner has filtered nothing, so it calls
    # every ignore unused.
    stderr = "/x/osv-scanner.toml has unused ignores:\n - GHSA-a\n"
    scanner = _scanner(tmp_path, exit=127, stdout="", stderr=stderr)
    code, out = _run(scan, capsys, scanner, _pins(tmp_path))
    assert code == 2
    assert "NOTE:" not in out


@pytest.mark.parametrize(
    ("spec", "code", "title"),
    [
        (
            {"advisories": {"alpha": [["GHSA-%a"]]}},
            1,
            "Advisory found",
        ),
        ({"drop": ["alpha"]}, 2, "Scan could not run"),
    ],
)
def test_github_annotation(
    scan, capsys, tmp_path, monkeypatch, spec, code, title
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    spec = dict(spec, stderr="50% done\r\n")
    got, out = _run(
        scan, capsys, _scanner(tmp_path, **spec), _pins(tmp_path)
    )
    assert got == code
    annotations = [
        line for line in out.split("\n") if line.startswith("::")
    ]
    assert len(annotations) == 1
    assert annotations[0].startswith(f"::error title={title}::")
    assert "\r" not in annotations[0]
    assert "%0A" in annotations[0]
    if code == 1:
        assert "GHSA-%25a" in annotations[0]


def test_escaping(scan):
    assert scan.escape("100%\r\n%0A") == "100%25%0D%0A%250A"


def test_no_annotation_when_clean(scan, capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    code, out = _run(scan, capsys, _scanner(tmp_path), _pins(tmp_path))
    assert code == 0
    assert "::" not in out


def test_the_default_files_do_not_depend_on_the_cwd(tmp_path):
    scanner = _scanner(tmp_path)
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--scanner", scanner],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    argv = json.loads(Path(f"{scanner}.argv").read_text())
    assert [a for a in argv if a.startswith("requirements.txt:")] == [
        f"requirements.txt:{REPO / name}" for name in DEFAULTS
    ]
    last = done.stdout.splitlines()[-1]
    assert last.endswith(f"pins in {', '.join(DEFAULTS)}")


def test_every_accepted_advisory_has_a_reason():
    names = subprocess.run(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "--",
            "*osv-scanner.toml",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    accepted = {}
    for name in names:
        with (REPO / name).open("rb") as f:
            for entry in tomllib.load(f).get("IgnoredVulns", []):
                assert entry.get("id", "").strip(), name
                assert entry.get("reason", "").strip(), (name, entry)
                accepted[entry["id"]] = name
    plugin = "plugins/tracrpc_comment/osv-scanner.toml"
    assert accepted.get("GHSA-h35f-9h28-mq5c") == plugin
    assert accepted.get("GHSA-xmj3-9gf7-h52w") == plugin


def test_the_weekly_workflow_runs_the_script():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 reads the key `on` as the boolean True.
    triggers = workflow[True]
    assert triggers["schedule"] == [{"cron": "30 6 * * 1"}]
    seed = triggers["workflow_dispatch"]["inputs"][
        "seed_vulnerable_pin"
    ]
    assert seed["type"] == "boolean"
    assert seed["default"] is False
    assert workflow["permissions"] == {"contents": "read"}
    (job,) = workflow["jobs"].values()
    runs = [step.get("run", "") for step in job["steps"]]
    assert any("scripts/scan_advisories.py" in run for run in runs)
    assert not any("${{" in run for run in runs)
