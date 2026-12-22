"""Offline tests for ``scripts/store_sweep.py`` (Trac /trac_mcp_server #303).

The fetch phase builds the recall gate's corpus. A fetch that dropped a
document, or lost one to a filename collision, used to print a note on
stderr and still exit 0, so a script or a person trusting the exit code
measured an incomplete corpus. These tests pin the exit contract (0
complete, 1 incomplete or mismatched) and that the client is built
through ``bootstrap_config`` like the other scripts.
"""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "store_sweep.py"
)


def _load():
    spec = importlib.util.spec_from_file_location(
        "store_sweep_under_test", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sweep = _load()


class _Config:
    trac_url = "https://trac.example/auto_pm"


class FakeClient:
    """Two wiki pages and two tickets; ``bad`` makes one render fault."""

    def __init__(self, pages=("A", "B"), bad=(), tickets=()):
        self.config = _Config()
        self.pages = pages
        self.bad = set(bad)
        self.tickets = tickets

    def list_wiki_pages(self):
        return list(self.pages)

    def get_wiki_page(self, page):
        return f"body of {page}"

    def search_tickets(self, query):
        return list(self.tickets)

    def get_ticket(self, tid):
        return (tid, 0, 0, {"description": f"ticket {tid}"})

    def get_ticket_changelog(self, tid):
        return []

    def wiki_to_html(self, source):
        if source in {f"body of {p}" for p in self.bad}:
            raise RuntimeError("render fault")
        return f"<p>{source}</p>"


@pytest.fixture
def run(monkeypatch, tmp_path):
    def go(client):
        monkeypatch.setattr(sweep, "_client", lambda instance: client)
        return sweep.fetch(tmp_path, ("auto_pm",))

    return go


def test_clean_fetch_exits_zero(run):
    assert run(FakeClient()) == 0


def test_a_failed_document_exits_one(run):
    assert run(FakeClient(bad=("B",))) == 1


def test_a_filename_collision_exits_one(run):
    # "a/b" and "a__b" both cache as a__b.json: written != count.
    assert run(FakeClient(pages=("a/b", "a__b"))) == 1


def _stale(tmp_path):
    out = tmp_path / "auto_pm"
    out.mkdir(parents=True, exist_ok=True)
    (out / "gone_page.json").write_text("{}")
    return out / "gone_page.json"


def test_a_stale_file_from_an_earlier_fetch_exits_one(
    run, tmp_path, capsys
):
    stale = _stale(tmp_path)
    assert run(FakeClient()) == 1
    err = capsys.readouterr().err
    assert (
        "auto_pm: 1 stale file(s) from an earlier fetch are not on the "
        "store; fetch into an empty --cache" in err
    )
    assert "MISMATCH" not in err
    assert stale.exists()  # nothing is deleted from the cache


def test_a_collision_is_still_seen_beside_a_stale_file(
    run, tmp_path, capsys
):
    _stale(tmp_path)
    assert run(FakeClient(pages=("a/b", "a__b"))) == 1
    err = capsys.readouterr().err
    assert "MISMATCH -- 1 document(s) overwrote another" in err
    assert "1 stale file(s)" in err


def test_a_clean_run_into_an_empty_cache_reports_no_stale(run, capsys):
    assert run(FakeClient()) == 0
    err = capsys.readouterr().err
    assert "stale" not in err
    assert "MISMATCH" not in err


def test_main_returns_the_fetch_result(monkeypatch, tmp_path, run):
    monkeypatch.setattr(
        sweep, "_client", lambda i: FakeClient(bad=("A",))
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "store_sweep",
            "fetch",
            "--cache",
            str(tmp_path),
            "--instances",
            "x",
        ],
    )
    assert sweep.main() == 1


def _env(monkeypatch, **values):
    for name in (
        "TRAC_URL",
        "TRAC_USERNAME",
        "TRAC_PASSWORD",
        "TRAC_INSECURE",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_client_is_built_through_bootstrap_config(
    monkeypatch, isolated_config
):
    _env(
        monkeypatch,
        TRAC_URL="https://trac.example/trac",
        TRAC_USERNAME="agent",
        TRAC_PASSWORD=" pw with spaces ",
        TRAC_INSECURE="1",
    )
    config = sweep._client("auto_pm").config
    assert config.trac_url == "https://trac.example/auto_pm"
    assert config.insecure is True
    assert config.password == " pw with spaces "


def test_the_bounded_dotenv_search_is_used(
    monkeypatch, isolated_config
):
    _env(monkeypatch)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")
    (isolated_config / ".git").mkdir()
    env_file = isolated_config / ".env"
    env_file.write_text(
        "TRAC_URL=https://dot.example/trac\n"
        "TRAC_USERNAME=u\nTRAC_PASSWORD=p\n"
    )
    env_file.chmod(0o600)
    try:
        config = sweep._client("trac_mcp_server").config
    finally:
        for name in ("TRAC_URL", "TRAC_USERNAME", "TRAC_PASSWORD"):
            monkeypatch.delenv(name, raising=False)
    assert config.trac_url == "https://dot.example/trac_mcp_server"


def test_missing_credentials_are_a_clear_error(
    monkeypatch, isolated_config
):
    _env(monkeypatch)
    with pytest.raises(SystemExit) as raised:
        sweep._client("auto_pm")
    message = str(raised.value)
    assert "store_sweep" in message
    assert "credentials" in message
    assert "TRAC_URL" in message
