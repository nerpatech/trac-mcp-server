"""Closing a session logs no error from the SDK (Trac /trac_mcp_server #169).

``mcp`` 1.30.0 logged ``Error in standalone SSE writer`` at ERROR on every
streamable-http session close: the client's DELETE terminates the
transport, which closes the receive stream the standalone GET writer is
iterating. 2.4 handles that close itself, so ``http_app`` no longer
filters the record (#343); this pins that it stays quiet.
"""

import logging
import time

import anyio
import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.test_mcp.test_http_identity import (
    _LEGACY_TOKEN,
    _free_port,
    _make_identity_probe_server,
    _probe_server_config,
    _running_app,
)

_SDK_LOGGER = "mcp.server.streamable_http"
_WRITER_CLOSED = "Closing standalone SSE writer"


class TestSessionCloseIsQuiet:
    def test_closing_a_session_logs_no_error_from_the_sdk_transport(
        self, caplog
    ):
        """Closing a streamable-http session (the client's DELETE) must
        not log an ERROR from the SDK's server transport (#169).

        Real uvicorn server (in its own thread) and the SDK's real
        client, no mocks. The SDK logs ``Closing standalone SSE writer``
        at DEBUG from ``standalone_sse_writer``'s ``finally``; the test
        waits for that record, so it cannot pass before the close path
        has run, and fails with a clear message if the client's GET
        stream or the close never happened.
        """
        caplog.set_level(logging.DEBUG, logger=_SDK_LOGGER)

        def _sdk_records() -> list[logging.LogRecord]:
            return [
                r for r in list(caplog.records) if r.name == _SDK_LOGGER
            ]

        async def _body():
            port = _free_port()
            with _running_app(
                _make_identity_probe_server(),
                _probe_server_config(port),
            ) as base_url:
                async with (
                    httpx2.AsyncClient(
                        headers={
                            "Authorization": f"Bearer {_LEGACY_TOKEN}"
                        }
                    ) as http,
                    streamable_http_client(
                        f"{base_url}/mcp", http_client=http
                    ) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    await session.list_tools()
                # The session is closed (DELETE sent). Wait up to ~5 s
                # for the server's writer cleanup to log its record.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if any(
                        r.getMessage() == _WRITER_CLOSED
                        for r in _sdk_records()
                    ):
                        return
                    await anyio.sleep(0.05)

        anyio.run(_body)

        records = _sdk_records()
        seen = [(r.levelname, r.getMessage()) for r in records]
        assert any(r.getMessage() == _WRITER_CLOSED for r in records), (
            f"never saw the SDK's {_WRITER_CLOSED!r} record within 5 s "
            "of closing the session: the close path, or the client's "
            f"GET stream, did not happen. Records seen: {seen}"
        )
        assert [
            (r.levelname, r.getMessage())
            for r in records
            if r.levelno >= logging.ERROR
        ] == []
