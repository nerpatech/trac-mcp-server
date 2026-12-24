"""A wiki write whose reply is lost is "outcome unknown", not "nothing
stored" (Trac /trac_mcp_server #354).

The failures come from real sockets: a server that takes the XML-RPC POST
and answers badly or not at all, a refused port, and a TLS server with a
certificate that does not verify.
"""

import asyncio
import socket
import ssl
import subprocess
import threading
import time
import xml.parsers.expat
import xmlrpc.client
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests

from trac_mcp_server.config import Config
from trac_mcp_server.core import client as client_module
from trac_mcp_server.core.client import TracClient
from trac_mcp_server.mcp.tools.registry import ToolRegistry
from trac_mcp_server.mcp.tools.wiki_file import WIKI_FILE_SPECS
from trac_mcp_server.mcp.tools.wiki_write import WIKI_WRITE_SPECS

_PAGE_INFO = {"name": "P", "version": 1, "author": "a"}


@contextmanager
def _trac(tls: ssl.SSLContext | None = None, **behaviour):
    """A Trac whose answer to each wiki method is ``behaviour[method]``
    (default: a method-not-found fault). Yields (base URL, methods seen).
    """
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def _answer(self, status, body, **headers):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name.replace("_", "-"), value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            method = xmlrpc.client.loads(body)[1]
            assert method is not None
            method = method.removeprefix("wiki.")
            seen.append(method)
            how = behaviour.get(method, "nomethod")
            if how == "stored":
                self._xml(True)
            elif how == "info":
                self._xml(_PAGE_INFO)
            elif how == "nomethod":
                self._xml(
                    xmlrpc.client.Fault(
                        -32601, f'RPC method "wiki.{method}" not found'
                    )
                )
            elif how == "fault":
                self._xml(
                    xmlrpc.client.Fault(403, "WIKI_MODIFY denied")
                )
            elif how == "close":
                self.close_connection = True
            elif how == "slow":
                time.sleep(1.5)
                self.close_connection = True
            elif how in ("403", "502"):
                self._answer(int(how), b"no")
            elif how == "garbage":
                self._answer(200, b"Service temporarily unavailable")
            elif how == "html":
                self._answer(200, b"<html><body>Log in</body></html>")
            elif how == "cut":
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"ff\r\n<?xml")
                self.close_connection = True
            elif how == "bad-gzip":
                self._answer(200, b"not gzip", Content_Encoding="gzip")

        def _xml(self, value):
            if not isinstance(value, xmlrpc.client.Fault):
                value = (value,)
            text = xmlrpc.client.dumps(value, methodresponse=True)
            self._answer(200, text.encode(), Content_Type="text/xml")

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    if tls is not None:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
        httpd.handle_error = lambda request, client_address: None
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    scheme = "http" if tls is None else "https"
    try:
        yield f"{scheme}://127.0.0.1:{httpd.server_port}", seen
    finally:
        httpd.shutdown()
        httpd.server_close()


def _client(url: str, **settings) -> TracClient:
    return TracClient(
        Config(trac_url=url, username="u", password="p", **settings)
    )


def _unknown():
    return client_module.WikiPageWriteOutcomeUnknown


@pytest.mark.parametrize(
    "how, cause",
    [
        ("close", requests.ConnectionError),
        ("slow", requests.ReadTimeout),
        ("cut", requests.exceptions.ChunkedEncodingError),
        ("bad-gzip", requests.exceptions.ContentDecodingError),
        ("502", requests.HTTPError),
        ("garbage", xml.parsers.expat.ExpatError),
        ("html", xmlrpc.client.ResponseError),
    ],
)
def test_a_lost_reply_to_put_page_is_outcome_unknown(how, cause):
    with _trac(putPage=how) as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url, rpc_timeout=1).put_wiki_page("P", "text", "c")
    err = info.value
    assert type(err) is _unknown(), repr(err)
    assert isinstance(err.cause, cause)
    assert err.__cause__ is err.cause
    assert err.page_name == "P"
    assert "was sent" in str(err) and "may be stored" in str(err)
    assert not isinstance(err, (ValueError, xmlrpc.client.Fault))
    # No re-read and no retry inside the client.
    assert seen == ["putPage"]


def test_a_lost_reply_to_the_conditional_put_is_outcome_unknown():
    with _trac(putPageIfVersion="close") as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url).put_wiki_page("P", "text", "c", 1)
    assert type(info.value) is _unknown(), repr(info.value)
    assert seen == ["putPageIfVersion"]


def test_a_lost_reply_after_the_precheck_is_outcome_unknown():
    with _trac(getPageInfo="info", putPage="502") as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url).put_wiki_page("P", "text", "c", 1)
    assert type(info.value) is _unknown(), repr(info.value)
    assert seen == ["putPageIfVersion", "getPageInfo", "putPage"]


@pytest.mark.parametrize(
    "how, error",
    [("close", requests.ConnectionError), ("502", requests.HTTPError)],
)
def test_a_failing_precheck_read_is_the_plain_error(how, error):
    with _trac(getPageInfo=how) as (url, seen):
        with pytest.raises(error):
            _client(url).put_wiki_page("P", "text", "c", 1)
    assert "putPage" not in seen


@pytest.mark.parametrize(
    "how, error",
    [("403", requests.HTTPError), ("fault", xmlrpc.client.Fault)],
)
def test_a_refused_write_is_the_plain_error(how, error):
    with _trac(putPage=how) as (url, _):
        with pytest.raises(error):
            _client(url).put_wiki_page("P", "text", "c")


def test_a_refused_port_is_the_plain_error():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(requests.ConnectionError):
        _client(f"http://127.0.0.1:{port}").put_wiki_page(
            "P", "text", "c"
        )


def test_an_unresolvable_host_is_the_plain_error(monkeypatch):
    def no_such_host(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name not known")

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(socket, "getaddrinfo", no_such_host)
    with pytest.raises(requests.ConnectionError):
        _client("http://trac.invalid").put_wiki_page("P", "text", "c")


def test_a_connect_timeout_is_the_plain_error():
    client = _client("http://127.0.0.1:1")
    with patch.object(
        requests.Session,
        "post",
        side_effect=requests.ConnectTimeout("timed out"),
    ):
        with pytest.raises(requests.ConnectTimeout):
            client.put_wiki_page("P", "text", "c")


def test_a_certificate_that_does_not_verify_is_the_plain_error(
    tmp_path,
):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-days", "1", "-subj", "/CN=127.0.0.1",
            "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", str(key), "-out", str(cert),
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    with _trac(tls=context, putPage="stored") as (url, seen):
        with pytest.raises(requests.exceptions.SSLError):
            _client(url).put_wiki_page("P", "text", "c")
    assert seen == []


@pytest.mark.parametrize(
    "specs, tool, args, behaviour",
    [
        (
            WIKI_WRITE_SPECS,
            "wiki_create",
            {"page_name": "P", "content": "x"},
            {"putPageIfVersion": "close"},
        ),
        (
            WIKI_WRITE_SPECS,
            "wiki_update",
            {"page_name": "P", "content": "x", "version": 1},
            {"putPageIfVersion": "close"},
        ),
        (
            WIKI_FILE_SPECS,
            "wiki_file_push",
            {"page_name": "P", "content": "x", "format": "tracwiki"},
            {"getPageInfo": "info", "putPageIfVersion": "close"},
        ),
    ],
)
def test_the_wiki_write_tools_report_write_outcome_unknown(
    specs, tool, args, behaviour, monkeypatch
):
    async def no_gate(*a, **k):
        return None, []

    for module in ("wiki_write", "wiki_file"):
        monkeypatch.setattr(
            f"trac_mcp_server.mcp.tools.{module}.gate_or_refuse",
            no_gate,
        )
    with _trac(**behaviour) as (url, _):
        result = asyncio.run(
            ToolRegistry(specs).call_tool(tool, args, _client(url))
        )
    text = result.content[0].text
    assert result.is_error
    assert text.startswith("Error (write_outcome_unknown): "), text
    assert "may be stored" in text
    assert "wiki_get(page_name='P') before writing again" in text
    assert "retry later" not in text
