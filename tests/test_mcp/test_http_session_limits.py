"""The mcp 2.x session manager's new limits are off (Trac /trac_mcp_server
#343): 1.26 had none, sessions stay open for hours, and attachments are
uploaded inline."""

import trac_mcp_server.mcp.http_app as http_app
from tests.test_mcp.wire_harness import (
    free_port,
    http_request,
    open_session,
    rpc,
    running_app,
    served_globals,
)
from trac_mcp_server.config_schema import ServerConfig


def test_a_session_has_no_idle_timeout_and_no_session_cap(monkeypatch):
    made = []

    class Recording(http_app.StreamableHTTPSessionManager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(
        http_app, "StreamableHTTPSessionManager", Recording
    )
    http_app.build_http_app(
        http_app.Server("t"),
        ServerConfig(transport="http", host="127.0.0.1", port=1),
    )
    assert made[0].session_idle_timeout is None
    assert made[0].max_sessions is None


def test_a_request_body_over_4_mib_is_served():
    config = ServerConfig(
        transport="http", host="127.0.0.1", port=free_port()
    )
    with served_globals(), running_app(config) as port:
        _, session = open_session(port)
        # Unknown tool: the answer proves the body was read and dispatched.
        status, _, answer = http_request(
            port,
            rpc(
                "tools/call",
                {
                    "name": "no_such_tool",
                    "arguments": {"content": "x" * (5 * 1024 * 1024)},
                },
            ),
            session,
        )
    assert status == 200, answer
    assert "no_such_tool" in answer["result"]["content"][0]["text"]
