"""A write whose reply is lost is "outcome unknown", not "nothing
stored": wiki pages (Trac /trac_mcp_server #354) and every other write
(#360).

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
from trac_mcp_server.config_schema import ServerConfig
from trac_mcp_server.core import client as client_module
from trac_mcp_server.core.client import TicketCreateTimeout, TracClient
from trac_mcp_server.mcp.server import advertised_specs
from trac_mcp_server.mcp.tools.registry import ToolRegistry
from trac_mcp_server.mcp.tools.wiki_file import WIKI_FILE_SPECS
from trac_mcp_server.mcp.tools.wiki_write import WIKI_WRITE_SPECS

_PAGE_INFO = {"name": "P", "version": 1, "author": "a"}
_NOW = xmlrpc.client.DateTime("20260812T12:00:00")
_TICKET = [5, _NOW, _NOW, {"summary": "S", "_ts": "1"}]


@contextmanager
def _trac(tls: ssl.SSLContext | None = None, **behaviour):
    """A Trac whose answer to each method is ``behaviour[method]``
    (default: a method-not-found fault). A wiki method goes by its name
    without ``wiki.``, any other by its full name. Yields (base URL,
    methods seen).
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
            elif how == "ticket":
                self._xml(_TICKET)
            elif how == "empty":
                self._xml([])
            elif how == "nomethod":
                name = method if "." in method else f"wiki.{method}"
                self._xml(
                    xmlrpc.client.Fault(
                        -32601, f'RPC method "{name}" not found'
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
    assert text.endswith(f"\n\nAction: {_PAGE_CHECK}"), text
    assert "retry later" not in text


# ---- every other write (#360) ----

_DATA = xmlrpc.client.Binary(b"x")


def _ticket_check(n=5):
    return (
        f"Read ticket #{n} with ticket_get(ticket_id={n}) on the same "
        "instance before writing again."
    )


_TICKET_ATTACHMENTS = (
    "List the attachments of ticket #5 with "
    "ticket_attachment_list(ticket_id=5) on the same instance before "
    "writing again."
)
_PAGE_CHECK = (
    "Read the page with wiki_get(page_name='P') on the same instance "
    "before writing again."
)
_PAGE_ATTACHMENTS = (
    "List the attachments of page 'P' with "
    "wiki_attachment_list(page_name='P') on the same instance before "
    "writing again."
)
_REPLACING_UPLOAD = (
    "Compare the stored file with "
    "wiki_attachment_get(page_name='P', filename='f') on the same "
    "instance before writing again."
)
_UPLOAD = (
    f"{_REPLACING_UPLOAD} If that name was taken, it is stored under "
    "another one: see wiki_attachment_list(page_name='P')."
)
_MILESTONE = (
    "Read milestone 'm' with milestone_get(name='m') on the same "
    "instance before writing again."
)
_COMPONENTS = (
    "List the components with ticket_component_list() on the same "
    "instance before writing again."
)


def _enum_check(kind):
    return (
        f"List the values with ticket_enum_list(enum_type='{kind}') on "
        "the same instance before writing again."
    )


_CREATE_CHECK = (
    "Search for it with "
    "ticket_search(query='summary=S&order=id&desc=1') on the same "
    "instance before creating it again."
)

# (method on the wire, the client call, the check, "stored" or "done")
_WRITES = [
    ("ticket.update",
     lambda c: c.update_ticket(5, "c", base_ts="1"),
     _ticket_check(), "stored"),
    ("ticket.create",
     lambda c: c.create_ticket("S", "d"),
     _CREATE_CHECK, "stored"),
    ("ticket.delete",
     lambda c: c.delete_ticket(5),
     _ticket_check(), "done"),
    ("ticket.editComment",
     lambda c: c.edit_ticket_comment(5, 3, "x"),
     _ticket_check(), "stored"),
    ("ticket.deleteComment",
     lambda c: c.delete_ticket_comment(5, 3),
     _ticket_check(), "done"),
    ("ticket.replyToComment",
     lambda c: c.reply_to_ticket_comment(5, 3, "x"),
     _ticket_check(), "stored"),
    ("ticket.putAttachment",
     lambda c: c.put_ticket_attachment(5, "f", "d", _DATA),
     _TICKET_ATTACHMENTS, "stored"),
    ("ticket.deleteAttachment",
     lambda c: c.delete_ticket_attachment(5, "f"),
     _TICKET_ATTACHMENTS, "done"),
    ("deletePage",
     lambda c: c.delete_wiki_page("P"),
     _PAGE_CHECK, "done"),
    ("putAttachmentEx",
     lambda c: c.put_wiki_attachment("P", "f", "d", _DATA),
     _UPLOAD, "stored"),
    ("deleteAttachment",
     lambda c: c.delete_wiki_attachment("P/f"),
     _PAGE_ATTACHMENTS, "done"),
    ("ticket.milestone.create",
     lambda c: c.create_milestone("m", {}),
     _MILESTONE, "stored"),
    ("ticket.milestone.update",
     lambda c: c.update_milestone("m", {}),
     _MILESTONE, "stored"),
    ("ticket.milestone.delete",
     lambda c: c.delete_milestone("m"),
     _MILESTONE, "done"),
    ("ticket.component.create",
     lambda c: c.create_component("x"),
     _COMPONENTS, "stored"),
    ("ticket.component.delete",
     lambda c: c.delete_component("x"),
     _COMPONENTS, "done"),
    ("ticket.priority.create",
     lambda c: c.create_enum("priority", "x"),
     _enum_check("priority"), "stored"),
    ("ticket.priority.delete",
     lambda c: c.delete_enum("priority", "x"),
     _enum_check("priority"), "done"),
    ("ticket.version.create",
     lambda c: c.create_enum("version", "x"),
     _enum_check("version"), "stored"),
    ("ticket.version.delete",
     lambda c: c.delete_enum("version", "x"),
     _enum_check("version"), "done"),
]  # fmt: skip


def _base():
    return client_module.WriteOutcomeUnknown


@pytest.mark.parametrize(
    "method, call, check, outcome",
    _WRITES,
    ids=[row[0] for row in _WRITES],
)
def test_a_dropped_connection_is_outcome_unknown(
    method, call, check, outcome
):
    with _trac(**{method: "close"}) as (url, seen):
        with pytest.raises(Exception) as info:
            call(_client(url))
    err = info.value
    assert type(err) is _base(), repr(err)
    assert err.check == check
    assert isinstance(err.cause, requests.ConnectionError)
    assert err.__cause__ is err.cause
    assert "was sent, but no answer came back: " in str(err)
    assert str(err).endswith(f"It may be {outcome}.")
    assert seen == [method]


_LOST = [
    ("slow", requests.ReadTimeout),
    ("502", requests.HTTPError),
    ("garbage", xml.parsers.expat.ExpatError),
]


@pytest.mark.parametrize("how, cause", _LOST)
def test_a_lost_reply_to_ticket_update_is_outcome_unknown(how, cause):
    with _trac(**{"ticket.update": how}) as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url, rpc_timeout=1).update_ticket(
                5, "c", base_ts="1"
            )
    assert type(info.value) is _base(), repr(info.value)
    assert isinstance(info.value.cause, cause)
    assert seen == ["ticket.update"]


@pytest.mark.parametrize("how, cause", _LOST[1:])
def test_a_lost_reply_to_ticket_create_is_not_searched_for(how, cause):
    with _trac(**{"ticket.create": how}) as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url).create_ticket("S", "d")
    assert type(info.value) is _base(), repr(info.value)
    assert isinstance(info.value.cause, cause)
    assert info.value.check == _CREATE_CHECK
    assert seen == ["ticket.create"]


def test_a_slow_create_with_a_failing_search_is_outcome_unknown():
    with _trac(**{"ticket.create": "slow"}) as (url, seen):
        with pytest.raises(Exception) as info:
            _client(url, rpc_timeout=1).create_ticket("S", "d")
    err = info.value
    assert type(err) is _base(), repr(err)
    assert isinstance(err.cause, requests.ReadTimeout)
    assert err.__cause__ is err.cause
    assert err.check == _CREATE_CHECK
    assert seen == ["ticket.create", "ticket.query"]


def test_a_slow_create_with_an_empty_search_keeps_its_own_answer():
    behaviour = {"ticket.create": "slow", "ticket.query": "empty"}
    with _trac(**behaviour) as (url, _):
        with pytest.raises(TicketCreateTimeout) as info:
            _client(url, rpc_timeout=1).create_ticket("S", "d")
    assert info.value.ticket_id is None


def test_a_connect_timeout_on_create_is_raised_without_a_search():
    client = _client("http://127.0.0.1:1")
    with patch.object(
        requests.Session,
        "post",
        side_effect=requests.ConnectTimeout("timed out"),
    ) as post:
        with pytest.raises(requests.ConnectTimeout):
            client.create_ticket("S", "d")
    assert post.call_count == 1


@pytest.mark.parametrize(
    "summary, check",
    [
        (
            " a&b ",
            "Search for it with "
            "ticket_search(query='summary=a\\\\&b&order=id&desc=1') on "
            "the same instance before creating it again.",
        ),
        (
            "cost $USER",
            "Search for the summary 'cost $USER' with ticket_search, "
            "newest first, on the same instance before creating it again.",
        ),
        (
            "^C ignored",
            "Search for the summary '^C ignored' with ticket_search, "
            "newest first, on the same instance before creating it again.",
        ),
    ],
)
def test_the_create_check_escapes_the_summary(summary, check):
    with _trac(**{"ticket.create": "close"}) as (url, _):
        with pytest.raises(Exception) as info:
            _client(url).create_ticket(summary, "d")
    assert info.value.check == check


_PLAIN = [
    ("403", requests.HTTPError),
    ("fault", xmlrpc.client.Fault),
]


@pytest.mark.parametrize("how, error", _PLAIN)
@pytest.mark.parametrize(
    "method, call", [(row[0], row[1]) for row in _WRITES[:2]]
)
def test_a_refused_ticket_write_is_the_plain_error(
    method, call, how, error
):
    with _trac(**{method: how}) as (url, _):
        with pytest.raises(error):
            call(_client(url))


@pytest.mark.parametrize("call", [row[1] for row in _WRITES[:2]])
def test_a_refused_port_on_a_ticket_write_is_the_plain_error(call):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(requests.ConnectionError):
        call(_client(f"http://127.0.0.1:{port}"))


def test_a_replacing_wiki_upload_has_no_other_name_to_look_for():
    with _trac(putAttachmentEx="close") as (url, _):
        with pytest.raises(Exception) as info:
            _client(url).put_wiki_attachment(
                "P", "f", "d", _DATA, replace=True
            )
    assert info.value.check == _REPLACING_UPLOAD


def test_a_failing_read_before_an_update_is_the_plain_error():
    with _trac(**{"ticket.get": "close"}) as (url, seen):
        with pytest.raises(requests.ConnectionError):
            _client(url).update_ticket(5, "c")
    assert seen == ["ticket.get"]


_B64 = "eA=="
_TOOLS = [
    ("ticket_create", {"summary": "S", "description": "d"},
     "ticket.create", _CREATE_CHECK),
    ("ticket_update", {"ticket_id": 5, "comment": "c", "base_ts": "1"},
     "ticket.update", _ticket_check()),
    ("ticket_delete", {"ticket_id": 5, "base_ts": "1"},
     "ticket.delete", _ticket_check()),
    ("ticket_comment_edit",
     {"ticket_id": 5, "cnum": 3, "comment": "x", "base_ts": "1"},
     "ticket.editComment", _ticket_check()),
    ("ticket_comment_delete",
     {"ticket_id": 5, "cnum": 3, "base_ts": "1"},
     "ticket.deleteComment", _ticket_check()),
    ("ticket_comment_reply", {"ticket_id": 5, "cnum": 3, "comment": "x"},
     "ticket.replyToComment", _ticket_check()),
    ("ticket_attachment_put",
     {"ticket_id": 5, "filename": "f", "content_base64": _B64},
     "ticket.putAttachment", _TICKET_ATTACHMENTS),
    ("ticket_attachment_delete", {"ticket_id": 5, "filename": "f"},
     "ticket.deleteAttachment", _TICKET_ATTACHMENTS),
    ("wiki_delete", {"page_name": "P"}, "deletePage", _PAGE_CHECK),
    ("wiki_attachment_put",
     {"page_name": "P", "filename": "f", "content_base64": _B64},
     "putAttachmentEx", _UPLOAD),
    ("wiki_attachment_put",
     {"page_name": "P", "filename": "f", "content_base64": _B64,
      "replace": True},
     "putAttachmentEx", _REPLACING_UPLOAD),
    ("wiki_attachment_delete", {"page_name": "P", "filename": "f"},
     "deleteAttachment", _PAGE_ATTACHMENTS),
    ("milestone_create", {"name": "m"},
     "ticket.milestone.create", _MILESTONE),
    ("milestone_update", {"name": "m", "attributes": {"description": "d"}},
     "ticket.milestone.update", _MILESTONE),
    ("milestone_delete", {"name": "m"},
     "ticket.milestone.delete", _MILESTONE),
    ("ticket_component_create", {"name": "x"},
     "ticket.component.create", _COMPONENTS),
    ("ticket_component_delete", {"name": "x"},
     "ticket.component.delete", _COMPONENTS),
    ("ticket_enum_create", {"enum_type": "priority", "name": "x"},
     "ticket.priority.create", _enum_check("priority")),
    ("ticket_enum_delete", {"enum_type": "priority", "name": "x"},
     "ticket.priority.delete", _enum_check("priority")),
]  # fmt: skip


def _call_tool(url, tool, args):
    registry = ToolRegistry(advertised_specs(ServerConfig(), []))
    return asyncio.run(
        registry.call_tool(tool, args, _client(url, write_gate=False))
    )


@pytest.mark.parametrize(
    "tool, args, method, check", _TOOLS, ids=[row[0] for row in _TOOLS]
)
def test_the_write_tools_report_write_outcome_unknown(
    tool, args, method, check
):
    # getPage and ticket.get are the reads some tools make first.
    behaviour = {"ticket.get": "ticket", "getPage": "stored"}
    with _trac(**behaviour, **{method: "close"}) as (url, seen):
        result = _call_tool(url, tool, args)
    text = result.content[0].text
    assert method in seen, (seen, text)
    assert result.is_error
    assert text.startswith("Error (write_outcome_unknown): "), text
    assert text.endswith(f"\n\nAction: {check}"), text
    assert "retry later" not in text


@pytest.mark.parametrize(
    "tool, args, method, check",
    [
        (
            "ticket_batch_create",
            {"tickets": [{"summary": "S", "description": "d"}]},
            "ticket.create",
            _CREATE_CHECK,
        ),
        (
            "ticket_batch_update",
            {"updates": [{"ticket_id": 5, "comment": "c"}]},
            "ticket.update",
            _ticket_check(),
        ),
        (
            "ticket_batch_delete",
            {"tickets": [{"ticket_id": 5, "base_ts": "1"}]},
            "ticket.delete",
            _ticket_check(),
        ),
    ],
)
def test_a_batch_item_reports_write_outcome_unknown(
    tool, args, method, check
):
    with _trac(**{"ticket.get": "ticket", method: "close"}) as (url, _):
        result = _call_tool(url, tool, args)
    (failed,) = result.structured_content["failed"]
    error = failed["error"]
    assert error.startswith("write_outcome_unknown: The "), error
    assert "was sent, but no answer came back" in error
    assert error.endswith(f" {check}"), error
    assert error in result.content[0].text
