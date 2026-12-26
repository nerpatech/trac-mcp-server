"""Port numbers for tests that release a port and use it later.

A port bound to 0 and closed again is free only until something else
takes it. Under pytest-xdist that something is another worker's server
or outgoing connection, so there each worker takes its ports from its
own slice below Linux's ephemeral range (32768 and up), where neither a
bind to port 0 nor a connect can land (Trac /trac_mcp_server #366).
"""

import os
import random
import socket

_FIRST = 10000
_END = 32768

# The system source: two suites running at once rarely meet, and a
# test's random.seed() has no effect.
_rng = random.SystemRandom()


def worker_slice(index: int, count: int) -> range:
    """The ports of worker ``index`` among ``count`` workers.

    The index wraps: xdist numbers the replacement of a crashed worker
    past the worker count.
    """
    size = (_END - _FIRST) // count
    start = _FIRST + (index % count) * size
    return range(start, start + size)


def _bind(port: int) -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
        return sock.getsockname()[1]


def free_port() -> int:
    """A port on 127.0.0.1 that was free a moment ago."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker is None:
        return _bind(0)
    ports = worker_slice(
        int(worker.removeprefix("gw")),
        int(os.environ["PYTEST_XDIST_WORKER_COUNT"]),
    )
    for port in _rng.sample(ports, len(ports)):
        try:
            return _bind(port)
        except OSError:
            continue
    raise RuntimeError(
        f"no free port on 127.0.0.1 in the slice of worker {worker}"
    )
