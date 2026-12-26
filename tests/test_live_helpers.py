"""Offline tests for the live rows' /trac_test URL (Trac #203).

`trac_test_url()` derives the destructive-test instance from TRAC_URL's
host and port, unless TRAC_TEST_URL names it outright (rookery #69 moves
/trac_test to its own origin, and a 308 across ports drops Basic
credentials). `trac_test_registry()` makes a server/handler stack that
resolves ``instance="/trac_test"`` land on the same URL. No network.
"""

import dataclasses
import xmlrpc.client

import pytest

from tests import live_helpers
from tests.live_helpers import is_trac_test_url, trac_test_url
from trac_mcp_server.config import Config
from trac_mcp_server.instances import Identity

PROJECT_URL = "http://trac.example.org:8000/some_project"
DERIVED = "http://trac.example.org:8000/trac_test"
OWN_ORIGIN = "http://trac.example.org:8001/trac_test"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TRAC_URL", PROJECT_URL)
    monkeypatch.delenv("TRAC_TEST_URL", raising=False)
    return monkeypatch


def _default_config() -> Config:
    return Config(trac_url=PROJECT_URL, username="u", password="p")


class TestTracTestUrl:
    def test_unset_derives_from_trac_url_host_and_port(self, env):
        assert trac_test_url() == DERIVED

    def test_unset_drops_trac_urls_project_path(self, env):
        env.setenv("TRAC_URL", "https://h.example.org:9443/a/b/c")
        assert trac_test_url() == "https://h.example.org:9443/trac_test"

    def test_set_is_used_verbatim(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        assert trac_test_url() == OWN_ORIGIN

    def test_set_has_its_trailing_slash_stripped(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN + "/")
        assert trac_test_url() == OWN_ORIGIN

    def test_set_is_not_derived_from_trac_url(self, env):
        env.setenv("TRAC_URL", "http://other.example.com/x")
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        assert trac_test_url() == OWN_ORIGIN

    def test_empty_is_treated_as_unset(self, env):
        env.setenv("TRAC_TEST_URL", "")
        assert trac_test_url() == DERIVED

    def test_a_path_not_ending_in_trac_test_raises(self, env):
        env.setenv(
            "TRAC_TEST_URL", "http://trac.example.org:8001/auto_pm"
        )
        with pytest.raises(ValueError, match="TRAC_TEST_URL"):
            trac_test_url()

    def test_a_bare_origin_raises(self, env):
        env.setenv("TRAC_TEST_URL", "http://trac.example.org:8001")
        with pytest.raises(ValueError, match="TRAC_TEST_URL"):
            trac_test_url()

    @pytest.mark.parametrize(
        "bad",
        [
            "/trac_test",
            "trac.example.org:8001/trac_test",
            "ftp://h/trac_test",
            "http:///trac_test",
        ],
    )
    def test_a_value_without_http_scheme_and_host_raises(
        self, env, bad
    ):
        env.setenv("TRAC_TEST_URL", bad)
        with pytest.raises(ValueError, match="TRAC_TEST_URL"):
            trac_test_url()

    @pytest.mark.parametrize(
        "bad",
        [
            "http://user:s3cret@h:8001/trac_tst",
            "http://user:s3cret@h:8001/trac_test_x",
            "user:s3cret@h:8001/trac_test",
        ],
    )
    def test_the_error_never_echoes_the_value(self, env, bad):
        env.setenv("TRAC_TEST_URL", bad)
        with pytest.raises(ValueError) as info:
            trac_test_url()
        for text in (str(info.value), repr(info.value)):
            assert "s3cret" not in text
            assert "user:" not in text
            assert "TRAC_TEST_URL" in text

    def test_the_path_error_names_the_path(self, env):
        env.setenv("TRAC_TEST_URL", "http://h:8001/trac_tst")
        with pytest.raises(ValueError, match="/trac_tst"):
            trac_test_url()

    def test_the_result_always_passes_the_write_guard(self, env):
        assert is_trac_test_url(trac_test_url())
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN + "/")
        assert is_trac_test_url(trac_test_url())

    def test_config_uses_the_resolved_url(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        env.setenv("TRAC_USERNAME", "u")
        env.setenv("TRAC_PASSWORD", "p")
        assert live_helpers.trac_test_config().trac_url == OWN_ORIGIN


class TestTracTestRegistry:
    @pytest.mark.parametrize("set_var", [False, True])
    def test_trac_test_resolves_to_trac_test_url(self, env, set_var):
        if set_var:
            env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        registry = live_helpers.trac_test_registry(_default_config())
        resolved = registry.resolve("/trac_test")
        assert resolved.trac_url == trac_test_url()
        assert resolved.trac_url == (OWN_ORIGIN if set_var else DERIVED)

    @pytest.mark.parametrize("set_var", [False, True])
    def test_credentials_are_the_default_configs(self, env, set_var):
        if set_var:
            env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        registry = live_helpers.trac_test_registry(_default_config())
        resolved = registry.resolve("/trac_test")
        assert (resolved.username, resolved.password) == ("u", "p")

    def test_a_caller_identity_replaces_the_credentials(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        registry = live_helpers.trac_test_registry(_default_config())
        identity = Identity(name="i", username="alice", password="pw")
        resolved = registry.resolve("/trac_test", identity)
        assert resolved.trac_url == OWN_ORIGIN
        assert (resolved.username, resolved.password) == ("alice", "pw")

    def test_the_default_instance_is_untouched(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        registry = live_helpers.trac_test_registry(_default_config())
        assert registry.resolve(None).trac_url == PROJECT_URL


class TestRegistryKeepsTheRowsConfig:
    def test_a_non_default_field_is_inherited(self, env):
        config = dataclasses.replace(
            _default_config(), write_gate=False
        )
        assert config.write_gate is False
        for set_var in (False, True):
            if set_var:
                env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
            resolved = live_helpers.trac_test_registry(config).resolve(
                live_helpers.TEST_INSTANCE
            )
            assert resolved.write_gate is False
            assert resolved.trac_url == trac_test_url()

    def test_unset_config_matches_the_old_empty_registry(self, env):
        from trac_mcp_server.instances import InstanceRegistry

        config = dataclasses.replace(
            _default_config(), write_gate=False
        )
        old = InstanceRegistry(config, {}).resolve("/trac_test")
        new = live_helpers.trac_test_registry(config).resolve(
            "/trac_test"
        )
        assert new == old


class TestRegistryReload:
    def test_the_trac_test_spec_survives_a_declared_reload(
        self, env, monkeypatch
    ):
        from trac_mcp_server import instances

        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        monkeypatch.setattr(
            instances, "load_declared_instances", lambda: {}
        )
        cfg = Config(
            trac_url="http://trac.example.org:8000/proj",
            username="u",
            password="p",
        )
        registry = live_helpers.trac_test_registry(cfg)
        before = registry.resolve("/trac_test")
        assert before.trac_url == OWN_ORIGIN
        # A config / TRAC_INSTANCES file changed mtime: the real
        # _reload_if_changed replaces _declared from the loader.
        monkeypatch.setattr(
            registry,
            "_snapshot_mtimes",
            lambda: {instances.Path("/nonexistent"): 1.0},
        )
        after = registry.resolve("/trac_test")
        assert registry._mtimes != {}  # the reload branch ran
        assert after.trac_url == OWN_ORIGIN


class _RenderingClient:
    """A client whose ``wiki_to_html`` answers one fixed document."""

    def __init__(self, html):
        self.html = html
        self.calls = []

    def wiki_to_html(self, source):
        self.calls.append(source)
        return self.html


def _link(href):
    return f'<p><a class="ext-link" href="{href}">x</a></p>'


class TestDispatcherUrls:
    """``dispatcher_urls``: Trac's rendered InterTrac targets, moved to
    ``trac_test_url()``'s origin."""

    REFS = ("trac_test:#5", "trac_test:ticket:5", "trac_test:wiki:A/B")

    def test_each_ref_keeps_its_rendered_target(self, env):
        env.setenv("TRAC_TEST_URL", OWN_ORIGIN)
        base = "http://trac.example.org:8000/trac_test/intertrac/"
        client = _RenderingClient(
            _link(base + "%235")
            + _link(base + "ticket%3A5")
            + _link(base + "wiki%3AA/B")
        )
        assert live_helpers.dispatcher_urls(client, *self.REFS) == [
            OWN_ORIGIN + "/intertrac/%235",
            OWN_ORIGIN + "/intertrac/ticket%3A5",
            OWN_ORIGIN + "/intertrac/wiki%3AA/B",
        ]
        assert client.calls == ["\n\n".join(self.REFS)]

    def test_a_trac_test_under_a_sub_path_is_accepted(self, env):
        client = _RenderingClient(
            _link("http://h/projects/trac_test/intertrac/%235")
        )
        assert live_helpers.dispatcher_urls(client, "trac_test:#5") == [
            DERIVED + "/intertrac/%235"
        ]

    def test_userinfo_in_the_test_url_is_dropped(self, env):
        env.setenv(
            "TRAC_TEST_URL",
            "http://user:dummy-pw@h:8001/trac_test",
        )
        client = _RenderingClient(
            _link("http://h/trac_test/intertrac/%235")
        )
        assert live_helpers.dispatcher_urls(client, "trac_test:#5") == [
            "http://h:8001/trac_test/intertrac/%235"
        ]

    def test_a_ref_rendered_as_plain_text_raises(self, env):
        client = _RenderingClient(
            _link(f"{DERIVED}/intertrac/%235") + "<p>other:#5</p>"
        )
        with pytest.raises(AssertionError, match="other:#5") as caught:
            live_helpers.dispatcher_urls(
                client, "trac_test:#5", "other:#5"
            )
        assert "[intertrac] trac_test" in str(caught.value)

    def test_a_foreign_instance_href_raises(self, env):
        client = _RenderingClient(
            _link("http://trac.example.org:8000/other/intertrac/%235")
        )
        with pytest.raises(AssertionError, match="other/intertrac"):
            live_helpers.dispatcher_urls(client, "other:#5")


class TestCleanup:
    """``cleanup``: a live row's teardown that does not hide residue."""

    def test_success_is_silent(self, recwarn):
        calls = []
        live_helpers.cleanup(
            lambda x: calls.append(x), 7, what="ticket 7"
        )
        assert calls == [7]
        assert len(recwarn) == 0

    @pytest.mark.parametrize("code", [404, 1])
    def test_a_not_found_fault_is_silent(self, recwarn, code):
        def delete(_name):
            raise xmlrpc.client.Fault(code, "Page 'X' does not exist")

        live_helpers.cleanup(delete, "X", what="wiki page X")
        assert len(recwarn) == 0

    def test_another_fault_warns_with_what_and_the_fault(self):
        def delete(_name):
            raise xmlrpc.client.Fault(403, "WIKI_DELETE is required")

        with pytest.warns(UserWarning) as caught:
            live_helpers.cleanup(delete, "X", what="wiki page X")
        message = str(caught[0].message)
        assert "wiki page X" in message
        assert "/trac_test" in message
        assert "Fault" in message
        assert "WIKI_DELETE is required" in message

    def test_any_other_exception_warns(self):
        def delete(_name):
            raise ConnectionError("connection refused")

        with pytest.warns(UserWarning) as caught:
            live_helpers.cleanup(delete, "X", what="ticket 9")
        message = str(caught[0].message)
        assert "ticket 9" in message
        assert "ConnectionError" in message
        assert "connection refused" in message
