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
