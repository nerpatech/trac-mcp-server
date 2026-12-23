"""Live rows for ticket #292: ``wiki_file_push`` with ``base_version``.

A push with a stale ``base_version`` is refused with ``version_conflict``
and the page is left as it was; a current one is stored. The offline
tests (``test_wiki_file.py``) stand in for Trac; these rows watch the
real server.

Style follows ``test_wiki_not_modified_live.py``: a per-run scratch page
on ``/trac_test``, created before each row and deleted after it, and the
client built explicitly for ``/trac_test`` through ``InstanceRegistry``,
never from the default ``TRAC_URL``. Writes go only to ``/trac_test``.
"""

import asyncio

import pytest

from trac_mcp_server.mcp.tools.wiki_file import (
    _handle_push as _handle_wiki_file_push,
)


def _text(result):
    return "\n".join(
        c.text for c in result.content if hasattr(c, "text")
    )


def _push(client, page, content, **extra):
    return asyncio.run(
        _handle_wiki_file_push(
            client,
            {
                "page_name": page,
                "content": content,
                "format": "tracwiki",
                **extra,
            },
        )
    )


@pytest.mark.live
class TestPushBaseVersionLive:
    """``base_version`` against REAL Trac."""

    BODY = "Seeded for the ticket 292 live row. Nothing to link.\n"

    @pytest.fixture
    def page(self):
        import uuid

        from tests.live_helpers import TEST_INSTANCE, trac_test_registry
        from trac_mcp_server.config_bootstrap import bootstrap_config
        from trac_mcp_server.core.client import TracClient

        config, _ = bootstrap_config()
        client = TracClient(
            trac_test_registry(config).resolve(TEST_INSTANCE)
        )
        name = f"Scratch/Ticket292BaseVersion{uuid.uuid4().hex[:8]}"
        client.put_wiki_page(name, self.BODY, "seed")
        try:
            yield client, name
        finally:
            try:
                client.delete_wiki_page(name)
            except Exception:
                pass

    def test_a_stale_base_version_is_refused_and_the_page_is_unchanged(
        self, page
    ):
        client, name = page
        read_at = client.get_wiki_page_info(name)["version"]
        # Someone else saves after the caller read the page.
        client.put_wiki_page(
            name, self.BODY + "Someone else's edit.\n", "other", read_at
        )
        current = client.get_wiki_page_info(name)["version"]
        assert current == read_at + 1
        stored = client.get_wiki_page(name)

        result = _push(
            client,
            name,
            self.BODY + "My edit.\n",
            base_version=read_at,
        )

        assert result.is_error, _text(result)
        text = _text(result)
        assert "Error (version_conflict)" in text
        assert f"version {current}" in text
        assert f"based on version {read_at}" in text
        assert f"base_version={current}" in text
        after = client.get_wiki_page_info(name)
        assert after["version"] == current, "the refused push stored"
        assert client.get_wiki_page(name) == stored

    def test_a_current_base_version_is_stored(self, page):
        client, name = page
        read_at = client.get_wiki_page_info(name)["version"]
        new_body = self.BODY + "My edit.\n"

        result = _push(client, name, new_body, base_version=read_at)

        assert not result.is_error, _text(result)
        assert result.structured_content["action"] == "updated"
        assert result.structured_content["version"] == read_at + 1
        assert client.get_wiki_page(name) == new_body

    def test_a_base_version_for_a_deleted_page_is_not_a_create(
        self, page
    ):
        client, name = page
        read_at = client.get_wiki_page_info(name)["version"]
        client.delete_wiki_page(name)

        result = _push(
            client, name, self.BODY + "My edit.\n", base_version=read_at
        )

        assert result.is_error, _text(result)
        assert "Error (version_conflict)" in _text(result)
        assert "does not exist" in _text(result)
        # Not recreated: Trac either faults or answers an empty info.
        try:
            info = client.get_wiki_page_info(name)
        except Exception:
            info = None
        assert not info, "the refused push created the page"
