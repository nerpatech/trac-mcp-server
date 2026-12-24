"""A real uvicorn server over ``build_http_app`` and a raw HTTP client.

Raw on purpose (Trac /trac_mcp_server #343): the wire tests compare the
bytes a client receives, so no SDK client may parse them first.
"""

import asyncio
import http.client
import json
import socket
import threading
import time
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock

import uvicorn

from trac_mcp_server.config import Config
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.instances import InstanceRegistry
from trac_mcp_server.mcp import server as server_module
from trac_mcp_server.mcp.http_app import build_http_app

TRAC_URL = "http://trac.invalid/env"
MODERN = "2026-07-28"
# What every 2026-07-28 request carries in ``params._meta``.
ENVELOPE = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {
        "name": "wire-test",
        "version": "1",
    },
    "io.modelcontextprotocol/clientCapabilities": {},
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 0,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "wire-test", "version": "1"},
    },
}


def fake_client() -> MagicMock:
    client = MagicMock()
    client.config = Config(
        trac_url=TRAC_URL, username="u", password="p"
    )
    client.write_gate = True
    client.validate_connection.return_value = [1, 2, 0]
    client.get_wiki_page.return_value = "= Title =\nbody\n"
    client.get_wiki_page_info.return_value = {
        "name": "WikiStart",
        "version": 3,
        "author": "a",
        "lastModified": 0,
        "comment": "",
    }
    client.list_wiki_pages.return_value = ["WikiStart"]
    return client


@contextmanager
def served_globals(read_only: bool = False):
    """Fill the server module's registries as ``main()`` does, with a
    fake Trac client behind the default instance."""
    config = Config(trac_url=TRAC_URL, username="u", password="p")
    instances = InstanceRegistry(config, {})
    instances.seed_default(fake_client())
    server_config = ServerConfig(read_only=read_only)
    server_module.set_instances(instances)
    server_module.set_instance_registry(instances)
    server_module.set_registry(
        server_module.build_registry(
            server_module.advertised_specs(server_config, []),
            None,
            server_config,
        )
    )
    try:
        yield instances
    finally:
        server_module.set_instances(None)
        server_module.set_instance_registry(None)
        server_module.set_registry(None)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def running_app(server_config: ServerConfig, mcp_server=None):
    """Serve on an ephemeral port in a thread with its own event loop (see
    ``test_http_identity._running_app``). Yields the port."""
    app = build_http_app(
        mcp_server or server_module.server, server_config
    )
    uv_server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=server_config.host,
            port=server_config.port,
            log_level="warning",
            log_config=None,
        )
    )
    thread = threading.Thread(
        target=lambda: asyncio.run(uv_server.serve()), daemon=True
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not uv_server.started:
            assert thread.is_alive(), "uvicorn exited before starting"
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        yield server_config.port
    finally:
        uv_server.should_exit = True
        thread.join(timeout=10)


def http_request(
    port: int,
    body: Any = None,
    headers: dict[str, str] | None = None,
    method: str = "POST",
) -> tuple[int, Any, Any]:
    """One request to ``/mcp``: ``(status, response headers, payload)``.
    The payload is the first SSE ``data`` message or the body, parsed as
    JSON where it parses."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    sent = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(headers or {}),
    }
    if body is not None and not isinstance(body, str):
        body = json.dumps(body)
    try:
        conn.request(method, "/mcp", body=body, headers=sent)
        response = conn.getresponse()
        content_type = response.headers.get("content-type", "")
        payload: Any = ""
        if "text/event-stream" in content_type:
            while line := response.readline():
                text = line.decode().rstrip("\r\n")
                if text.startswith("data:") and text[5:].strip():
                    payload = json.loads(text[5:])
                    break
        else:
            payload = response.read().decode()
            try:
                payload = json.loads(payload)
            except ValueError:
                pass
        return response.status, response.headers, payload
    finally:
        conn.close()


def open_session(
    port: int,
    initialize: dict = INITIALIZE,
    headers: dict[str, str] | None = None,
) -> tuple[dict, dict[str, str]]:
    """``initialize`` + ``notifications/initialized``; returns the
    initialize answer and the headers of the session's next requests."""
    status, response_headers, answer = http_request(
        port, initialize, headers
    )
    assert status == 200, (status, answer)
    session = {
        **(headers or {}),
        "mcp-session-id": response_headers["mcp-session-id"],
        "mcp-protocol-version": answer["result"]["protocolVersion"],
    }
    status, _, _ = http_request(
        port,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        session,
    )
    assert status == 202
    return answer, session


def rpc(method: str, params: Any = None, request_id: int = 1) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def modern(
    method: str, params: dict | None = None, request_id: object = 1
) -> tuple[dict, dict[str, str]]:
    """A 2026-07-28 request: ``(message, headers)``. There is no session;
    the version and the method are in the headers and in the body."""
    params = dict(params or {})
    params["_meta"] = {**params.get("_meta", {}), **ENVELOPE}
    headers = {"mcp-protocol-version": MODERN, "mcp-method": method}
    name = params.get("name", params.get("uri"))
    if name is not None:
        headers["mcp-name"] = name
    message = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params,
    }
    return message, headers
