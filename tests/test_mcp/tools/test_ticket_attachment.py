"""Tests for ticket_attachment tool handlers.

Covers put / get / list / delete with mocked TracClient. A live
round-trip test marked ``@pytest.mark.live`` is also included; gate it
behind ``--run-live`` (see conftest.py).
"""

import xmlrpc.client
from unittest.mock import MagicMock

import mcp.types as types
import pytest

from trac_mcp_server.mcp.tools.errors import build_error_response
from trac_mcp_server.mcp.tools.registry import ToolRegistry
from trac_mcp_server.mcp.tools.ticket_attachment import (
    TICKET_ATTACHMENT_SPECS,
)

# These tests exercise the server-side path forms (ticket #111).
pytestmark = pytest.mark.usefixtures("local_file_access")

_REGISTRY = ToolRegistry(TICKET_ATTACHMENT_SPECS)


async def handle_ticket_attachment_tool(name, arguments, client):
    """Test shim: dispatch via ToolRegistry, translating unknown-tool
    errors into the validation_error envelope the tests expect."""
    try:
        return await _REGISTRY.call_tool(name, arguments, client)
    except ValueError as e:
        return build_error_response(
            "validation_error",
            str(e),
            "Use list_tools to see available tools.",
        )


def _make_client() -> MagicMock:
    """Create a minimal mock TracClient with config attribute."""
    client = MagicMock()
    client.config = MagicMock()
    client.config.trac_url = "http://localhost/trac"
    client.config.username = "user"
    client.config.password = "pass"
    return client


# =============================================================================
# _handle_put
# =============================================================================


class TestPut:
    """Tests for ticket_attachment_put handler."""

    async def test_put_reads_bytes_and_wraps_in_binary(self, tmp_path):
        """File bytes are read from disk and wrapped in xmlrpc.client.Binary."""
        attachment_file = tmp_path / "report.bin"
        payload = b"\x00\x01\x02hello\xffworld"
        attachment_file.write_bytes(payload)

        client = _make_client()
        client.put_ticket_attachment.return_value = "report.bin"

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 42,
                "file_path": str(attachment_file),
                "description": "benchmark verdict",
            },
            client,
        )

        assert isinstance(result, types.CallToolResult)
        assert result.isError is None or result.isError is False

        # Verify the bytes flowed through Binary unchanged
        client.put_ticket_attachment.assert_called_once()
        call_args = client.put_ticket_attachment.call_args
        (
            ticket_id_arg,
            filename_arg,
            description_arg,
            binary_arg,
            replace_arg,
        ) = call_args[0]
        assert ticket_id_arg == 42
        assert filename_arg == "report.bin"
        assert description_arg == "benchmark verdict"
        assert isinstance(binary_arg, xmlrpc.client.Binary)
        assert binary_arg.data == payload
        assert replace_arg is False

        assert result.structuredContent["ticket_id"] == 42
        assert (
            result.structuredContent["requested_filename"]
            == "report.bin"
        )
        assert (
            result.structuredContent["attached_filename"]
            == "report.bin"
        )
        assert result.structuredContent["renamed_on_collision"] is False
        assert result.structuredContent["bytes_uploaded"] == len(
            payload
        )
        assert result.structuredContent["replace"] is False

    async def test_put_filename_override(self, tmp_path):
        """Explicit filename overrides the basename of file_path."""
        attachment_file = tmp_path / "local-name.txt"
        attachment_file.write_bytes(b"abc")

        client = _make_client()
        client.put_ticket_attachment.return_value = "remote-name.txt"

        await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 1,
                "file_path": str(attachment_file),
                "filename": "remote-name.txt",
            },
            client,
        )

        call_args = client.put_ticket_attachment.call_args
        assert call_args[0][1] == "remote-name.txt"

    async def test_put_replace_true(self, tmp_path):
        """replace=True is forwarded to TracClient."""
        attachment_file = tmp_path / "data.txt"
        attachment_file.write_bytes(b"x")

        client = _make_client()
        client.put_ticket_attachment.return_value = "data.txt"

        await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 5,
                "file_path": str(attachment_file),
                "replace": True,
            },
            client,
        )

        call_args = client.put_ticket_attachment.call_args
        assert call_args[0][4] is True

    async def test_put_rename_on_collision(self, tmp_path):
        """When Trac renames the file (replace=False, name clash), surface
        BOTH requested + stored names and set renamed_on_collision=True.

        Mirrors RESEARCH Pitfall 5: callers MUST be able to detect that the
        attachment was stored under a different name than they asked for.
        """
        attachment_file = tmp_path / "report.bin"
        attachment_file.write_bytes(b"x")

        client = _make_client()
        # Server returns a renamed filename to avoid collision with an
        # existing attachment of the same name.
        client.put_ticket_attachment.return_value = "report.2.bin"

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 7,
                "file_path": str(attachment_file),
                "filename": "report.bin",
                "replace": False,
            },
            client,
        )

        assert isinstance(result, types.CallToolResult)
        assert result.isError is None or result.isError is False
        assert (
            result.structuredContent["requested_filename"]
            == "report.bin"
        )
        assert (
            result.structuredContent["attached_filename"]
            == "report.2.bin"
        )
        assert result.structuredContent["renamed_on_collision"] is True
        assert result.structuredContent["replace"] is False

    async def test_put_missing_ticket_id(self, tmp_path):
        attachment_file = tmp_path / "x.txt"
        attachment_file.write_bytes(b"x")

        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {"file_path": str(attachment_file)},
            client,
        )
        assert result.isError is True
        assert "ticket_id is required" in result.content[0].text

    async def test_put_missing_file_path(self):
        """Neither file_path nor content_base64: the inline form is the
        one asked for (ticket #111)."""
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put", {"ticket_id": 1}, client
        )
        assert result.isError is True
        assert "content_base64 is required" in result.content[0].text
        client.put_ticket_attachment.assert_not_called()

    async def test_put_relative_path_rejected(self):
        """validate_file_path rejects non-absolute paths."""
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {"ticket_id": 1, "file_path": "relative/path.txt"},
            client,
        )
        assert result.isError is True
        assert "validation_error" in result.content[0].text

    async def test_put_nonexistent_file_rejected(self, tmp_path):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 1,
                "file_path": str(tmp_path / "no_such_file.bin"),
            },
            client,
        )
        assert result.isError is True
        assert "validation_error" in result.content[0].text

    async def test_put_xmlrpc_fault_translated(self, tmp_path):
        """XML-RPC fault is converted to structured error."""
        attachment_file = tmp_path / "x.txt"
        attachment_file.write_bytes(b"x")

        client = _make_client()
        client.put_ticket_attachment.side_effect = xmlrpc.client.Fault(
            1, "Ticket 999 does not exist"
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {"ticket_id": 999, "file_path": str(attachment_file)},
            client,
        )
        assert result.isError is True
        assert "not_found" in result.content[0].text


# =============================================================================
# _handle_get
# =============================================================================


class TestPutRefusesUnsafeFilename:
    """Trac #302 (TG10): '/', backslash and NUL in a put filename."""

    @pytest.mark.parametrize(
        ("name", "label"),
        [("a/b.txt", "'/'"), ("a\\b.txt", "'\\\\'"), ("a\x00b", "NUL")],
    )
    async def test_refused_without_rpc(self, name, label):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 42,
                "content_base64": "aGk=",
                "filename": name,
            },
            client,
        )
        assert result.isError is True
        text = result.content[0].text
        assert "validation_error" in text
        assert label in text
        client.put_ticket_attachment.assert_not_called()

    async def test_content_base64_without_filename_refused(self):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {"ticket_id": 42, "content_base64": "aGk="},
            client,
        )
        assert result.isError is True
        text = result.content[0].text
        assert "validation_error" in text
        assert "filename is required" in text
        client.put_ticket_attachment.assert_not_called()

    async def test_plain_name_still_goes_through(self):
        client = _make_client()
        client.put_ticket_attachment.return_value = "ok.txt"
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": 42,
                "content_base64": "aGk=",
                "filename": "ok.txt",
            },
            client,
        )
        assert not result.isError
        client.put_ticket_attachment.assert_called_once()

    def test_description_says_refused(self):
        spec = next(
            s
            for s in TICKET_ATTACHMENT_SPECS
            if s.tool.name == "ticket_attachment_put"
        )
        desc = spec.tool.inputSchema["properties"]["filename"][
            "description"
        ]
        assert "refused" in desc


class TestGet:
    """Tests for ticket_attachment_get handler."""

    async def test_get_writes_bytes_to_output_path(self, tmp_path):
        """Bytes returned by TracClient are written verbatim to output_path."""
        out_file = tmp_path / "downloaded.bin"
        payload = b"\x00\x01binary-data\xff\xfe"

        client = _make_client()
        client.get_ticket_attachment.return_value = payload

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {
                "ticket_id": 7,
                "filename": "report.bin",
                "output_path": str(out_file),
            },
            client,
        )

        assert isinstance(result, types.CallToolResult)
        assert result.isError is None or result.isError is False
        assert out_file.read_bytes() == payload
        assert result.structuredContent["bytes_written"] == len(payload)
        assert result.structuredContent["filename"] == "report.bin"

        client.get_ticket_attachment.assert_called_once_with(
            7, "report.bin"
        )

    async def test_get_handles_xmlrpc_binary_payload(self, tmp_path):
        """If TracClient returns xmlrpc.client.Binary, payload is unwrapped."""
        out_file = tmp_path / "out.bin"
        payload = b"hello"

        client = _make_client()
        client.get_ticket_attachment.return_value = (
            xmlrpc.client.Binary(payload)
        )

        await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {
                "ticket_id": 1,
                "filename": "x",
                "output_path": str(out_file),
            },
            client,
        )

        assert out_file.read_bytes() == payload

    async def test_get_missing_ticket_id(self, tmp_path):
        out_file = tmp_path / "out.bin"
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {"filename": "x", "output_path": str(out_file)},
            client,
        )
        assert result.isError is True
        assert "ticket_id is required" in result.content[0].text

    async def test_get_missing_filename(self, tmp_path):
        out_file = tmp_path / "out.bin"
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {"ticket_id": 1, "output_path": str(out_file)},
            client,
        )
        assert result.isError is True
        assert "filename is required" in result.content[0].text

    async def test_get_missing_output_path(self):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {"ticket_id": 1, "filename": "x"},
            client,
        )
        assert result.isError is True
        assert "output_path is required" in result.content[0].text

    async def test_get_invalid_output_path(self):
        """Output path with nonexistent parent dir is rejected."""
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {
                "ticket_id": 1,
                "filename": "x",
                "output_path": "/nonexistent/dir/out.bin",
            },
            client,
        )
        assert result.isError is True
        assert "validation_error" in result.content[0].text

    async def test_get_xmlrpc_fault_translated(self, tmp_path):
        out_file = tmp_path / "out.bin"
        client = _make_client()
        client.get_ticket_attachment.side_effect = xmlrpc.client.Fault(
            1, "Attachment 'missing.bin' does not exist"
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {
                "ticket_id": 1,
                "filename": "missing.bin",
                "output_path": str(out_file),
            },
            client,
        )
        assert result.isError is True
        assert "not_found" in result.content[0].text
        assert not out_file.exists()


# =============================================================================
# _handle_list
# =============================================================================


class TestList:
    """Tests for ticket_attachment_list handler."""

    async def test_list_returns_structured_attachments(self):
        client = _make_client()
        client.list_ticket_attachments.return_value = [
            (
                "report.bin",
                "verdict",
                1024,
                "2024-01-01T00:00:00",
                "alice",
            ),
            ("notes.txt", "", 64, "2024-01-02T00:00:00", "bob"),
        ]

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {"ticket_id": 42}, client
        )

        assert isinstance(result, types.CallToolResult)
        assert result.structuredContent["count"] == 2
        attachments = result.structuredContent["attachments"]
        assert attachments[0]["filename"] == "report.bin"
        assert attachments[0]["size"] == 1024
        assert attachments[0]["author"] == "alice"
        assert attachments[1]["filename"] == "notes.txt"
        # A non-empty list proves the ticket exists: no extra call.
        client.get_ticket.assert_not_called()

    async def test_list_empty(self):
        client = _make_client()
        client.list_ticket_attachments.return_value = []
        client.get_ticket.return_value = (42, 0, 0, {"summary": "x"})

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {"ticket_id": 42}, client
        )
        assert result.structuredContent["count"] == 0
        assert "no attachments" in result.content[0].text
        client.get_ticket.assert_called_once_with(42)

    async def test_list_missing_ticket_is_not_found(self):
        """Trac's listAttachments does not check the parent (#253)."""
        client = _make_client()
        client.list_ticket_attachments.return_value = []
        client.get_ticket.side_effect = xmlrpc.client.Fault(
            404, "Ticket 99999 does not exist."
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {"ticket_id": 99999}, client
        )
        assert result.isError is True
        assert "not_found" in result.content[0].text

    async def test_list_missing_ticket_id(self):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {}, client
        )
        assert result.isError is True
        assert "ticket_id is required" in result.content[0].text


# =============================================================================
# _handle_delete
# =============================================================================


class TestDelete:
    """Tests for ticket_attachment_delete handler."""

    async def test_delete_calls_client(self):
        client = _make_client()
        client.delete_ticket_attachment.return_value = True

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete",
            {"ticket_id": 42, "filename": "report.bin"},
            client,
        )

        assert isinstance(result, types.CallToolResult)
        assert result.isError is None or result.isError is False
        client.delete_ticket_attachment.assert_called_once_with(
            42, "report.bin"
        )
        assert result.structuredContent["ticket_id"] == 42
        assert result.structuredContent["filename"] == "report.bin"

    async def test_delete_missing_ticket_id(self):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete", {"filename": "x"}, client
        )
        assert result.isError is True
        assert "ticket_id is required" in result.content[0].text

    async def test_delete_missing_filename(self):
        client = _make_client()
        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete", {"ticket_id": 1}, client
        )
        assert result.isError is True
        assert "filename is required" in result.content[0].text

    async def test_delete_permission_denied(self):
        """Permission errors get a TICKET_ADMIN-specific corrective action."""
        client = _make_client()
        client.delete_ticket_attachment.side_effect = (
            xmlrpc.client.Fault(403, "Permission denied")
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete",
            {"ticket_id": 42, "filename": "x"},
            client,
        )
        assert result.isError is True
        assert "permission_denied" in result.content[0].text
        assert "TICKET_ADMIN" in result.content[0].text

    async def test_delete_real_403_shape_is_permission_denied(self):
        """TracXMLRPC's real PermissionError, Fault(403, ...), gets the
        handler's own corrective action (Trac #191)."""
        client = _make_client()
        client.delete_ticket_attachment.side_effect = (
            xmlrpc.client.Fault(
                403,
                "TICKET_ADMIN privileges are required to perform this "
                "operation on Ticket #5",
            )
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete",
            {"ticket_id": 5, "filename": "x"},
            client,
        )
        assert result.isError is True
        assert "permission_denied" in result.content[0].text
        assert "Deleting ticket attachments requires" in (
            result.content[0].text
        )

    async def test_delete_code_1_quoted_name_is_not_permission(self):
        """A code-1 fault is any TracError, and a name it quotes that
        contains 'Permission' is no evidence of a permission fault: the
        handler re-raises it, so the dispatcher reports a server error
        and not the handler's permission_denied (Trac #191)."""
        client = _make_client()
        client.delete_ticket_attachment.side_effect = (
            xmlrpc.client.Fault(
                1,
                "'Invalid attachment 'PermissionNotes'' while "
                "executing 'ticket.deleteAttachment()'",
            )
        )

        result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete",
            {"ticket_id": 5, "filename": "PermissionNotes"},
            client,
        )
        assert result.isError is True
        assert "server_error" in result.content[0].text
        assert "permission_denied" not in result.content[0].text
        assert "Deleting ticket attachments requires" not in (
            result.content[0].text
        )


# =============================================================================
# Unknown tool
# =============================================================================


async def test_unknown_tool_name():
    client = _make_client()
    result = await handle_ticket_attachment_tool(
        "ticket_attachment_unknown", {}, client
    )
    assert result.isError is True
    assert "validation_error" in result.content[0].text


# =============================================================================
# Live round-trip (push -> list -> get -> delete)
# =============================================================================


@pytest.mark.live
async def test_live_round_trip(tmp_path):
    """End-to-end: push a fixture file, list, get, verify bytes, delete.

    Requires --run-live and TRAC_URL/USERNAME/PASSWORD env vars. Runs
    on `/trac_test` (the host of TRAC_URL, whatever project TRAC_URL
    itself names) against a scratch ticket it creates first and
    deletes at the end (Trac #173). It used to need a
    TRAC_TEST_TICKET_ID and attach to that ticket on the default
    TRAC_URL store, and skipped without one.
    """
    import uuid

    from tests.live_helpers import trac_test_client

    filename = f"live-fixture-{uuid.uuid4().hex[:8]}.bin"

    # The destructive-test instance on the same host, whatever project
    # or sub-path TRAC_URL itself names.
    client = trac_test_client()

    fixture = tmp_path / filename
    payload = b"trac-mcp-server live attachment test \x00\x01\x02"
    fixture.write_bytes(payload)

    ticket_id = client.create_ticket(
        "Ticket173AttachmentLive",
        "Throwaway; deleted by the test.",
    )
    cleanup_error = None
    try:
        # Push
        push_result = await handle_ticket_attachment_tool(
            "ticket_attachment_put",
            {
                "ticket_id": ticket_id,
                "file_path": str(fixture),
                "description": "live round-trip fixture",
                "replace": True,
            },
            client,
        )
        assert (
            push_result.isError is None or push_result.isError is False
        )

        # List -- confirm it appears
        list_result = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {"ticket_id": ticket_id}, client
        )
        filenames = [
            a["filename"]
            for a in list_result.structuredContent["attachments"]
        ]
        assert filename in filenames

        # Get -- confirm byte-identical retrieval
        out_file = tmp_path / "downloaded.bin"
        get_result = await handle_ticket_attachment_tool(
            "ticket_attachment_get",
            {
                "ticket_id": ticket_id,
                "filename": filename,
                "output_path": str(out_file),
            },
            client,
        )
        assert get_result.isError is None or get_result.isError is False
        assert out_file.read_bytes() == payload

        # Delete -- clean up
        del_result = await handle_ticket_attachment_tool(
            "ticket_attachment_delete",
            {"ticket_id": ticket_id, "filename": filename},
            client,
        )
        assert del_result.isError is None or del_result.isError is False
    finally:
        try:
            client.delete_ticket(ticket_id)
        except Exception as exc:
            cleanup_error = exc
    # Reached only when the body passed: a body failure propagates
    # unchanged out of the finally above.
    if cleanup_error is not None:
        pytest.fail(
            f"ticket {ticket_id} left behind on /trac_test: "
            f"{cleanup_error!r}"
        )


@pytest.mark.live
async def test_live_list_existence_check():
    """A missing ticket is not_found; an existing one with no
    attachments lists count 0 (Trac #253). Scratch ticket on
    `/trac_test`, deleted at the end."""
    from tests.live_helpers import trac_test_client

    client = trac_test_client()

    missing = await handle_ticket_attachment_tool(
        "ticket_attachment_list", {"ticket_id": 99999999}, client
    )
    assert missing.isError is True
    assert "not_found" in missing.content[0].text

    ticket_id = client.create_ticket(
        "Ticket253AttachmentListLive",
        "Throwaway; deleted by the test.",
    )
    cleanup_error = None
    try:
        empty = await handle_ticket_attachment_tool(
            "ticket_attachment_list", {"ticket_id": ticket_id}, client
        )
        assert empty.isError is None or empty.isError is False
        assert empty.structuredContent["count"] == 0
    finally:
        try:
            client.delete_ticket(ticket_id)
        except Exception as exc:
            cleanup_error = exc
    if cleanup_error is not None:
        pytest.fail(
            f"ticket {ticket_id} left behind on /trac_test: "
            f"{cleanup_error!r}"
        )
