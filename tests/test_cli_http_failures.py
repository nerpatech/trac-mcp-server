"""What ``trac-mcp`` reports for a failing HTTP exchange, over real sockets.

The mcp 2.x client no longer raises a POST's HTTP status (Trac
/trac_mcp_server #343), and exit 3 ("nothing was stored") against exit 5
("may be stored") depends on it. A stdlib server plays the daemon, so the
SDK's client and the HTTP library under it are the real ones.
"""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.ports import free_port
from trac_mcp_server.cli import client as cli

_INIT_RESULT = {
    "protocolVersion": "2025-11-25",
    "capabilities": {"tools": {}},
    "serverInfo": {"name": "fake", "version": "0"},
}
_BIG = 2 * 1024 * 1024


@contextmanager
def _daemon(open_with=None, call_with=None):
    """A daemon answering ``initialize`` with ``open_with`` and
    ``tools/call`` with ``call_with``: a status, ``"drop"`` (close the
    connection unanswered), ``"cut"`` (end the event stream before the
    result), ``"big"`` (a 2 MiB result), a redirect target, or None for
    success. ``seen`` collects (path, method, Authorization)."""
    seen: list[tuple] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _answer(self, status, body=b"", **headers):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._answer(405)

        def do_DELETE(self):
            self._answer(200)

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            message = json.loads(self.rfile.read(size))
            method = message["method"]
            seen.append(
                (self.path, method, self.headers.get("Authorization"))
            )
            if "id" not in message:
                self._answer(202)
                return
            how = {
                "initialize": open_with,
                "tools/call": call_with,
            }.get(method)
            if isinstance(how, int):
                # A JSON-RPC error body, as the real daemon sends.
                error = {"code": -32600, "message": "refused"}
                self._answer(
                    how,
                    json.dumps(
                        {"jsonrpc": "2.0", "id": None, "error": error}
                    ).encode(),
                    Content_Type="application/json",
                )
                return
            if how == "drop":
                self.close_connection = True
                return
            if how and "/" in how and self.path == "/mcp":
                self._answer(307, Location=how)
                return
            if method == "initialize":
                result = _INIT_RESULT
            elif method == "tools/list":
                result = {"tools": []}
            else:
                text = "x" * _BIG if how == "big" else "Created"
                result = {
                    "content": [{"type": "text", "text": text}],
                    "structuredContent": {
                        "ticket_id": 9,
                        "message": text,
                    },
                }
            payload = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": result,
                }
            )
            body = f"event: message\ndata: {payload}\n\n".encode()
            if how == "cut":
                body = b": working\n\n"
            self._answer(
                200,
                body,
                Content_Type="text/event-stream",
                Mcp_Session_Id="s1",
            )

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()


def _create(tmp_path, base) -> int:
    body = tmp_path / "body.txt"
    body.write_text("text\n")
    return cli.main(
        [
            "--url",
            f"{base}/mcp",
            "ticket-create",
            "--summary",
            "s",
            "--description-file",
            str(body),
        ],
        cwd=tmp_path,
        environ={"TRAC_MCP_AUTH_TOKEN": "t"},
    )


@pytest.mark.parametrize(
    ("status", "said"),
    [
        (401, "HTTP 401 Unauthorized -- the bearer token was missing"),
        (403, "HTTP 403 Forbidden -- the server or a proxy refused"),
        (404, "HTTP 404 Not Found -- wrong URL path?"),
        (413, "HTTP 413 Request Entity Too Large -- the request body"),
        (500, "HTTP 500 Internal Server Error"),
        (503, "HTTP 503 Service Unavailable"),
    ],
)
def test_a_status_on_opening_is_named(tmp_path, capsys, status, said):
    with _daemon(open_with=status) as (base, _):
        assert _create(tmp_path, base) == cli.EXIT_CONNECT_ERROR
    err = capsys.readouterr().err
    assert said in err
    assert "was sent" not in err


@pytest.mark.parametrize(
    ("how", "code"),
    [
        (401, cli.EXIT_CONNECT_ERROR),
        (403, cli.EXIT_CONNECT_ERROR),
        (404, cli.EXIT_CONNECT_ERROR),
        (413, cli.EXIT_CONNECT_ERROR),
        (500, cli.EXIT_SENT_OUTCOME_UNKNOWN),
        (502, cli.EXIT_SENT_OUTCOME_UNKNOWN),
        (504, cli.EXIT_SENT_OUTCOME_UNKNOWN),
        ("drop", cli.EXIT_SENT_OUTCOME_UNKNOWN),
        ("cut", cli.EXIT_SENT_OUTCOME_UNKNOWN),
    ],
)
def test_a_failed_write_is_told_from_a_refused_one(
    tmp_path, capsys, how, code
):
    with _daemon(call_with=how) as (base, seen):
        assert _create(tmp_path, base) == code
    assert "tools/call" in [method for _, method, _ in seen]
    if isinstance(how, int):
        assert f"HTTP {how} " in capsys.readouterr().err


def test_a_closed_port_cannot_connect(tmp_path, capsys):
    base = f"http://127.0.0.1:{free_port()}"
    assert _create(tmp_path, base) == cli.EXIT_CONNECT_ERROR
    assert "cannot connect" in capsys.readouterr().err


def test_a_result_over_1_mib_arrives(tmp_path, capsys):
    with _daemon(call_with="big") as (base, _):
        assert _create(tmp_path, base) == cli.EXIT_OK
    assert len(capsys.readouterr().out) >= _BIG


def test_a_redirect_on_the_same_origin_is_followed(tmp_path):
    with _daemon(open_with="/moved", call_with="/moved") as (
        base,
        seen,
    ):
        assert _create(tmp_path, base) == cli.EXIT_OK
    assert ("/moved", "tools/call", "Bearer t") in seen


def test_the_token_does_not_follow_a_redirect_elsewhere(
    tmp_path, capsys
):
    with _daemon() as (other, other_seen):
        with _daemon(open_with=f"{other}/mcp") as (base, _):
            assert _create(tmp_path, base) == cli.EXIT_CONNECT_ERROR
    assert other in capsys.readouterr().err
    assert other_seen == []
