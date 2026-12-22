"""Ticket #311: a request slot is held only while a request is made.

``wiki_search``, ``ticket_render_check`` and ``wiki_render_check`` run
their requests under ``run_sync`` and everything else (waiting for
another search's cache refresh, splitting, indexing, scoring, lxml) with
no slot of TRAC_MAX_PARALLEL_REQUESTS.

Real substrate (auto_pm:wiki:Rules/testing/RealSubstrateNotMocks): the
real semaphore, threads and event loop, a real TracClient whose
``_rpc_request`` is ``FakeWiki``. Threads are held at a ``Gate``; there
is no sleep, and every wait has a timeout.
"""

import asyncio
import threading

import pytest
import requests

from tests.test_wiki_search_client import (
    FakeWiki,
    make_client,
    shown_names,
)
from trac_mcp_server.core import async_utils
from trac_mcp_server.core import client as client_module
from trac_mcp_server.core.async_utils import init_semaphore, run_sync
from trac_mcp_server.mcp.tools import render_check, wiki_read
from trac_mcp_server.mcp.tools.wiki_read import _handle_search
from trac_mcp_server.preview import live

# A held thread gives up after this long, so a regression cannot hang.
GATE_TIMEOUT = 30
# What must happen while a thread is held happens well within this, and
# this is shorter than GATE_TIMEOUT so the gate is still shut on failure.
TIMEOUT = 5

LISTING = "wiki.getRecentChanges"


class Gate:
    """Holds the first thread that calls ``hit`` until ``release``."""

    def __init__(self):
        self.entered = threading.Event()
        self._open = threading.Event()
        self._lock = threading.Lock()
        self._taken = False

    def hit(self) -> None:
        with self._lock:
            if self._taken:
                return
            self._taken = True
        self.entered.set()
        assert self._open.wait(GATE_TIMEOUT), "gate never released"

    def release(self) -> None:
        self._open.set()

    async def wait_entered(self) -> None:
        ok = await asyncio.to_thread(self.entered.wait, TIMEOUT)
        assert ok, "nothing reached the gate"


def gated(func, gate: Gate):
    def wrapper(*args, **kwargs):
        gate.hit()
        return func(*args, **kwargs)

    return wrapper


def gate_rpc(wiki: FakeWiki, method: str, gate: Gate):
    """Hold the first ``method`` request at ``gate``."""
    real = wiki.rpc

    def rpc(service, name, *params):
        if f"{service}.{name}" == method:
            gate.hit()
        return real(service, name, *params)

    wiki.rpc = rpc  # type: ignore[method-assign]


@pytest.fixture
def wiki():
    wiki = FakeWiki()
    wiki.put("Alpha", "alpha apple text\n")
    wiki.put("Beta", "beta banana text\n")
    wiki.put("Gamma", "gamma cherry text\n")
    return wiki


def search(client, query="text"):
    return asyncio.create_task(_handle_search(client, {"query": query}))


async def done(task):
    return await asyncio.wait_for(task, TIMEOUT)


async def found(task) -> list[str]:
    return sorted(shown_names(await done(task)))


async def unrelated_call_completes() -> None:
    try:
        answer = await asyncio.wait_for(run_sync(lambda: 42), TIMEOUT)
    except asyncio.TimeoutError:
        pytest.fail("an unrelated run_sync call got no slot")
    assert answer == 42


ALL = ["Alpha", "Beta", "Gamma"]


# -- what holds a slot --------------------------------------------------


async def test_searches_waiting_for_a_refresh_hold_no_slot(
    mock_config, wiki
):
    init_semaphore(2)
    gate = Gate()
    gate_rpc(wiki, LISTING, gate)
    client = make_client(mock_config, wiki)
    tasks = [search(client)]
    try:
        await gate.wait_entered()
        tasks += [search(client) for _ in range(4)]
        await asyncio.sleep(0)  # each runs to its first wait
        await unrelated_call_completes()
        assert not any(t.done() for t in tasks)
    finally:
        gate.release()
    for task in tasks:
        assert await found(task) == ALL


@pytest.mark.parametrize("stage", ["split", "bm25", "score"])
async def test_the_local_work_of_a_search_holds_no_slot(
    mock_config, wiki, monkeypatch, stage
):
    init_semaphore(1)
    gate = Gate()
    if stage == "split":
        targets = [(client_module, "split_sections")]
    elif stage == "bm25":
        targets = [(client_module, "BM25")]
    else:
        # The handler and ``search_wiki_pages`` each import the name.
        targets = [
            (client_module, "search_pages"),
            (wiki_read, "search_pages"),
        ]
    for module, name in targets:
        real = getattr(module, name, client_module.search_pages)
        monkeypatch.setattr(
            module, name, gated(real, gate), raising=False
        )
    client = make_client(mock_config, wiki)
    task = search(client)
    try:
        await gate.wait_entered()
        await unrelated_call_completes()
        assert not task.done()
    finally:
        gate.release()
    assert await found(task) == ALL


async def test_concurrent_cold_searches_read_each_page_once(
    mock_config, wiki
):
    init_semaphore(5)
    client = make_client(mock_config, wiki)
    results = await asyncio.wait_for(
        asyncio.gather(*[search(client) for _ in range(5)]), TIMEOUT
    )
    assert sorted(wiki.fetched) == ALL
    assert wiki.calls.count(LISTING) == 5
    texts = {r.content[0].text for r in results}
    assert len(texts) == 1
    assert sorted(shown_names(results[0])) == ALL


# -- cancellation and failure -------------------------------------------


async def test_a_search_cancelled_in_its_request_blocks_no_later_one(
    mock_config, wiki
):
    init_semaphore(2)  # the cancelled thread keeps its slot
    gate = Gate()
    gate_rpc(wiki, LISTING, gate)
    client = make_client(mock_config, wiki)
    first = search(client)
    try:
        await gate.wait_entered()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await done(first)
        assert await found(search(client)) == ALL
    finally:
        gate.release()
    assert await found(search(client)) == ALL


async def test_a_search_cancelled_while_waiting_leaves_the_turn(
    mock_config, wiki
):
    init_semaphore(2)
    gate = Gate()
    gate_rpc(wiki, LISTING, gate)
    client = make_client(mock_config, wiki)
    first = search(client)
    try:
        await gate.wait_entered()
        waiting = search(client)
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await done(waiting)
    finally:
        gate.release()
    assert await found(first) == ALL
    assert await found(search(client)) == ALL
    assert wiki.calls.count(LISTING) == 2  # the cancelled one sent none


async def test_a_failed_page_read_changes_nothing_and_frees_the_turn(
    mock_config, wiki
):
    init_semaphore(2)
    client = make_client(mock_config, wiki)
    assert await found(search(client)) == ALL  # index built
    cache = dict(client._wiki_cache)
    indexes = dict(client._wiki_scope_index)

    wiki.delete("Beta")
    wiki.put("Delta", "delta date text\n")  # new: must be fetched

    failing, second_listing = Gate(), Gate()
    listings: list[int] = []
    failed: list[int] = []
    real = wiki.rpc

    def rpc(service, method, *params):
        if f"{service}.{method}" == LISTING:
            listings.append(1)
            if len(listings) == 2:
                second_listing.hit()
        elif not failed:
            failed.append(1)
            failing.hit()
            raise requests.ConnectionError("connection dropped")
        return real(service, method, *params)

    client._rpc_request = rpc  # type: ignore[method-assign]
    first = search(client)
    try:
        await failing.wait_entered()
        second = search(client)
        await asyncio.sleep(0)
        failing.release()
        with pytest.raises(requests.ConnectionError):
            await done(first)
        await second_listing.wait_entered()
        assert client._wiki_cache == cache
        assert dict(client._wiki_scope_index) == indexes
    finally:
        failing.release()
        second_listing.release()
    assert await found(second) == ["Alpha", "Delta", "Gamma"]


# -- the render checks --------------------------------------------------


class _Page:
    status_code = 200
    text = (
        '<html><body><div class="description">'
        '<div class="searchable"><p>body</p></div>'
        "</div></body></html>"
    )

    def raise_for_status(self) -> None:
        pass


class _Session:
    def get(self, url, **kwargs):
        return _Page()


def _render_rpc(service, method, *params):
    full = f"{service}.{method}"
    if full == "ticket.get":
        return [1, None, None, {"description": "body"}]
    if full == "ticket.changeLog":
        return []
    if full == "wiki.getPageHTML":
        return "<html><body><p>body</p></body></html>"
    if full == "wiki.getPage":
        return "body"
    raise AssertionError(full)


@pytest.mark.parametrize(
    "handler,args",
    [
        ("_handle_ticket_render_check", {"ticket_id": 1}),
        ("_handle_wiki_render_check", {"page_name": "P"}),
    ],
    ids=["ticket", "wiki"],
)
async def test_parsing_a_rendered_page_holds_no_slot(
    mock_config, monkeypatch, handler, args
):
    init_semaphore(1)
    gate = Gate()
    # Inside ``ticket_sections`` / ``wiki_section``: lxml work.
    monkeypatch.setattr(
        live, "_absolutize", gated(live._absolutize, gate)
    )
    client = make_client(mock_config, FakeWiki())
    client._rpc_request = _render_rpc  # type: ignore[method-assign]
    session = _Session()
    client._get_session = lambda: session  # type: ignore
    task = asyncio.create_task(
        getattr(render_check, handler)(
            client, {**args, "check_targets": False}
        )
    )
    try:
        await gate.wait_entered()
        await unrelated_call_completes()
        assert not task.done()
    finally:
        gate.release()
    result = await done(task)
    assert not result.isError, result.content


# -- live ---------------------------------------------------------------


@pytest.mark.live
async def test_a_live_search_splitting_holds_no_slot(monkeypatch):
    """Requires --run-live. Reads /trac_test, writes nothing."""
    from tests.live_helpers import trac_test_client

    init_semaphore(1)
    assert async_utils._semaphore is not None
    gate = Gate()
    monkeypatch.setattr(
        client_module,
        "split_sections",
        gated(client_module.split_sections, gate),
    )
    client = trac_test_client()
    task = search(client, "wiki")
    try:
        await gate.wait_entered()
        assert await asyncio.wait_for(
            run_sync(client.get_server_time), TIMEOUT
        )
        assert not task.done()
    finally:
        gate.release()
    result = await asyncio.wait_for(task, GATE_TIMEOUT)
    assert not result.isError, result.content
