"""Shared helpers for the ticket/wiki attachment tool modules.

Both ``ticket_attachment.py`` and ``wiki_attachment.py`` wrap Trac
attachment XML-RPC calls that hand back the fetched bytes wrapped
differently depending on how the client decoded the
response. The coercion logic is identical for both realms -- an
attachment's bytes don't care whether they're attached to a ticket or a
wiki page -- so it lives once, in ``core.attachment_payload`` (which
the CLIs can import without loading this package), and is re-exported
here.
"""

import mcp.types as types

from ...core.attachment_payload import coerce_attachment_payload
from .errors import build_error_response

__all__ = ["coerce_attachment_payload", "refuse_unsafe_filename"]

# Characters a put refuses in an attachment name, with how the hint
# names each one.
_REFUSED_FILENAME_CHARS = (
    ("/", "'/'"),
    ("\\", "'\\\\'"),
    ("\x00", "NUL"),
)


def refuse_unsafe_filename(
    filename: str,
) -> types.CallToolResult | None:
    """A validation_error for a put filename holding ``/``, ``\\`` or NUL,
    else None. Called before any RPC.

    Trac would store such a name, but it could not be addressed reliably
    afterwards (the wiki path form is ``page/filename``, so a slash in
    the name is ambiguous). Get, list and delete are deliberately not
    checked, so an attachment stored earlier under such a name stays
    reachable wherever the RPC allows it.
    """
    for char, label in _REFUSED_FILENAME_CHARS:
        if char in filename:
            return build_error_response(
                "validation_error",
                f"filename {filename!r} contains {label}",
                f"Trac would store a name containing {label}, but it "
                "could not be addressed reliably afterwards. Choose a "
                "filename without '/', '\\' or NUL.",
            )
    return None
