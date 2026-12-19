"""Helpers shared by several test modules under ``tests/test_mcp``.

Plain functions, not fixtures: the tests call them directly (and more
than once) inside a test body, which a fixture cannot do. Only helpers
whose bodies are identical in two or more modules live here; a factory
that differs between modules stays in its own module (Trac
/trac_mcp_server #303).
"""

from unittest.mock import MagicMock


def make_client() -> MagicMock:
    """Create a minimal mock TracClient with config attribute."""
    client = MagicMock()
    client.config = MagicMock()
    client.config.trac_url = "http://localhost/trac"
    client.config.username = "user"
    client.config.password = "pass"
    return client
