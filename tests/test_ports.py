"""``tests.ports.free_port`` (Trac /trac_mcp_server #366)."""

import socket

import pytest

from tests import ports


@pytest.fixture
def under_xdist(monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "2")


class _InOrder:
    """Stands in for the random source: keeps the slice's order."""

    def sample(self, population, k):
        return list(population)[:k]


def _bind(port):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))


@pytest.mark.parametrize("count", [1, 2, 8, 16, 64])
def test_worker_slices_are_disjoint_and_in_range(count):
    slices = [ports.worker_slice(i, count) for i in range(count)]
    seen: set[int] = set()
    for one in slices:
        assert len(one) > 0
        assert one[0] >= 10000 and one[-1] <= 32767
        assert seen.isdisjoint(one)
        seen.update(one)


def test_a_replacement_worker_stays_in_the_range():
    # xdist numbers the replacement of a crashed worker past the count.
    assert ports.worker_slice(8, 8) == ports.worker_slice(0, 8)


def test_under_xdist_the_port_is_from_the_workers_slice(monkeypatch):
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    monkeypatch.setenv("PYTEST_XDIST_WORKER_COUNT", "8")
    port = ports.free_port()
    assert port in ports.worker_slice(3, 8)
    _bind(port)


def test_an_occupied_port_in_the_slice_is_skipped(
    under_xdist, monkeypatch
):
    free = ports.free_port()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        occupied = taken.getsockname()[1]
        monkeypatch.setattr(ports, "_rng", _InOrder())
        monkeypatch.setattr(
            ports, "worker_slice", lambda *_: [occupied, free]
        )
        assert ports.free_port() == free


def test_an_exhausted_slice_raises(under_xdist, monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        occupied = taken.getsockname()[1]
        monkeypatch.setattr(
            ports, "worker_slice", lambda *_: [occupied]
        )
        with pytest.raises(RuntimeError, match="no free port"):
            ports.free_port()


def test_outside_xdist_the_port_is_bindable(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    _bind(ports.free_port())
