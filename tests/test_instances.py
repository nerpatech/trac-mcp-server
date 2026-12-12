"""Tests for trac_mcp_server.instances -- multi-instance resolution.

Covers InstanceRegistry.resolve() (default / named / ad-hoc path / ad-hoc
same-host absolute / cross-host rejection / unknown name), credential
inheritance, client cache identity, describe() never leaking passwords,
load_declared_instances() merge precedence, and mtime-based live reload.
"""

import dataclasses
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from trac_mcp_server import instances
from trac_mcp_server.config import Config
from trac_mcp_server.instances import (
    Identity,
    InstanceRegistry,
    InstanceSpec,
    UnknownInstanceError,
    load_declared_instances,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _default_config(**overrides) -> Config:
    defaults = dict(
        trac_url="https://trac.example.org/trac_mcp_server",
        username="agent_rpc",
        password="secret",
        insecure=False,
    )
    defaults.update(overrides)
    return Config(**defaults)


@pytest.fixture(autouse=True)
def no_real_config_files():
    """Prevent InstanceRegistry from discovering the real repo config file.

    ``instances.py`` binds ``discover_config_files`` directly (not through
    ``config_bootstrap``), so it isn't covered by the patches other test
    modules use -- patch it here instead.
    """
    with patch(
        "trac_mcp_server.instances.discover_config_files",
        return_value=[],
    ):
        yield


# ---------------------------------------------------------------------------
# resolve() -- default
# ---------------------------------------------------------------------------


class TestResolveDefault:
    def test_none_returns_default(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})
        assert registry.resolve(None) is default

    def test_literal_default_returns_default(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})
        assert registry.resolve("default") is default


# ---------------------------------------------------------------------------
# resolve() -- named (declared) instances
# ---------------------------------------------------------------------------


class TestResolveNamed:
    def test_relative_url_joins_default_host(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        config = registry.resolve("bcs")

        assert config.trac_url == "https://trac.example.org/bcs"
        assert config.username == "agent_rpc"
        assert config.password == "secret"

    def test_explicit_credentials_override_default(self):
        default = _default_config()
        declared = {
            "other": InstanceSpec(
                name="other",
                url="https://trac.example.org/other",
                username="otheruser",
                password="otherpass",
            )
        }
        registry = InstanceRegistry(default, declared)

        config = registry.resolve("other")

        assert config.username == "otheruser"
        assert config.password == "otherpass"

    def test_unset_insecure_inherits_default(self):
        default = _default_config(insecure=True)
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        assert registry.resolve("bcs").insecure is True

    def test_explicit_insecure_overrides_default(self):
        default = _default_config(insecure=True)
        declared = {
            "bcs": InstanceSpec(name="bcs", url="/bcs", insecure=False)
        }
        registry = InstanceRegistry(default, declared)

        assert registry.resolve("bcs").insecure is False


# ---------------------------------------------------------------------------
# resolve() -- ad-hoc addressing
# ---------------------------------------------------------------------------


class TestResolveAdHoc:
    def test_path_resolves_against_default_host(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve("/auto_pm")

        assert config.trac_url == "https://trac.example.org/auto_pm"
        assert config.username == default.username
        assert config.password == default.password

    def test_absolute_same_host_url_allowed(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve("https://trac.example.org/core")

        assert config.trac_url == "https://trac.example.org/core"
        assert config.username == default.username

    def test_cross_host_url_rejected(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        with pytest.raises(
            UnknownInstanceError, match="different host"
        ):
            registry.resolve("https://evil.example.com/trac")

    def test_cross_host_error_lists_configured_names(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        with pytest.raises(UnknownInstanceError, match="bcs"):
            registry.resolve("https://evil.example.com/trac")

    def test_unknown_name_lists_configured_names(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        with pytest.raises(UnknownInstanceError, match="bcs"):
            registry.resolve("nonexistent")


# ---------------------------------------------------------------------------
# resolve() -- caller identity (ticket #102)
# ---------------------------------------------------------------------------


class TestResolveIdentity:
    """Every resolve() entry point takes an optional caller identity.

    An identity's credentials replace only *inherited* default
    credentials -- never a declared instance's own explicit ones (gap 3,
    CONFIRMED by the operator) -- and are a no-op when omitted, so every
    case here has a with-identity and a without-identity twin.
    """

    _IDENTITY = Identity(
        name="alice", username="alice-trac", password="alice-pw"
    )

    def test_none_with_identity_uses_identity_credentials(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve(None, self._IDENTITY)

        assert config.trac_url == default.trac_url
        assert config.username == "alice-trac"
        assert config.password == "alice-pw"

    def test_none_without_identity_is_exactly_today(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        assert registry.resolve(None, None) is default

    def test_default_literal_with_identity_uses_identity_credentials(
        self,
    ):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve("default", self._IDENTITY)

        assert config.username == "alice-trac"

    def test_declared_inherited_with_identity_uses_identity(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        config = registry.resolve("bcs", self._IDENTITY)

        assert config.username == "alice-trac"
        assert config.password == "alice-pw"

    def test_declared_inherited_without_identity_is_exactly_today(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        config = registry.resolve("bcs", None)

        assert config.username == default.username
        assert config.password == default.password

    def test_declared_explicit_credentials_win_over_identity(self):
        """Gap 3 (CONFIRMED): a declared instance's own explicit
        credentials are never replaced by the caller's identity."""
        default = _default_config()
        declared = {
            "other": InstanceSpec(
                name="other",
                url="https://trac.example.org/other",
                username="otheruser",
                password="otherpass",
            )
        }
        registry = InstanceRegistry(default, declared)

        config = registry.resolve("other", self._IDENTITY)

        assert config.username == "otheruser"
        assert config.password == "otherpass"

    def test_adhoc_path_with_identity_uses_identity(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve("/auto_pm", self._IDENTITY)

        assert config.username == "alice-trac"
        assert config.password == "alice-pw"

    def test_adhoc_path_without_identity_is_exactly_today(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve("/auto_pm", None)

        assert config.username == default.username
        assert config.password == default.password

    def test_adhoc_same_host_url_with_identity_uses_identity(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        config = registry.resolve(
            "https://trac.example.org/core", self._IDENTITY
        )

        assert config.username == "alice-trac"

    def test_cross_host_still_rejected_with_identity(self):
        """An identity does not loosen the cross-host restriction --
        rejection happens before any credential is chosen."""
        default = _default_config()
        registry = InstanceRegistry(default, {})

        with pytest.raises(
            UnknownInstanceError, match="different host"
        ):
            registry.resolve(
                "https://evil.example.com/trac", self._IDENTITY
            )


# ---------------------------------------------------------------------------
# resolve() -- synthesized Configs inherit the default's non-identity fields
# ---------------------------------------------------------------------------


_SYNTH_IDENTITY = Identity(
    name="alice", username="alice-trac", password="alice-pw"
)

# (name passed to resolve(), declared instances) for each resolve() entry
# form. Ticket #117.
_ENTRY_FORMS = {
    "default-none": (None, {}),
    "default-literal": ("default", {}),
    "declared": ("bcs", {"bcs": InstanceSpec(name="bcs", url="/bcs")}),
    "adhoc-path": ("/trac_test", {}),
    "adhoc-url": ("https://trac.example.org/trac_test", {}),
}


class TestSynthesizedConfigInheritsDefault:
    """Ticket #117: ``_synthesize`` built the Config field by field and
    dropped ``write_gate``, so the #64 kill switch (``write_gate=False``)
    never reached an identity call or an ``instance=`` call. Every
    Config ``resolve()`` returns must carry the default's fields.
    """

    @pytest.mark.parametrize("identity", [None, _SYNTH_IDENTITY])
    @pytest.mark.parametrize("form", sorted(_ENTRY_FORMS))
    def test_write_gate_false_is_inherited(self, form, identity):
        name, declared = _ENTRY_FORMS[form]
        registry = InstanceRegistry(
            _default_config(write_gate=False), declared
        )

        resolved = registry.resolve(name, identity)

        assert resolved.write_gate is False

    @pytest.mark.parametrize("identity", [None, _SYNTH_IDENTITY])
    @pytest.mark.parametrize("form", sorted(_ENTRY_FORMS))
    def test_write_gate_true_is_preserved(self, form, identity):
        name, declared = _ENTRY_FORMS[form]
        registry = InstanceRegistry(
            _default_config(write_gate=True), declared
        )

        resolved = registry.resolve(name, identity)

        assert resolved.write_gate is True

    @pytest.mark.parametrize("form", sorted(_ENTRY_FORMS))
    def test_every_other_field_is_inherited(self, form):
        """Guard for fields added to Config later: anything but the
        per-instance fields must equal the default's."""
        name, declared = _ENTRY_FORMS[form]
        default = _default_config(
            insecure=True,
            debug=True,
            max_parallel_requests=11,
            max_batch_size=123,
            rpc_timeout=17,
            write_gate=False,
        )
        registry = InstanceRegistry(default, declared)

        resolved = registry.resolve(name, _SYNTH_IDENTITY)

        per_instance = {
            "trac_url",
            "username",
            "password",
            "allowed_instances",
        }
        for f in dataclasses.fields(Config):
            if f.name in per_instance:
                continue
            assert getattr(resolved, f.name) == getattr(
                default, f.name
            ), f.name

    def test_allowed_instances_is_not_inherited_from_default(self):
        """The default's own allowlist scopes the default credentials
        only (ticket #110); an unrestricted identity's synthesized
        Config must be unrestricted, not carry the default's list."""
        default = _default_config(
            allowed_instances=frozenset(
                {"https://trac.example.org/trac_test"}
            )
        )
        registry = InstanceRegistry(default, {})
        unrestricted = Identity(
            name="alice",
            username="alice-trac",
            password="alice-pw",
            instances=None,
        )

        resolved = registry.resolve("/trac_test", unrestricted)

        assert resolved.allowed_instances is None


# ---------------------------------------------------------------------------
# get_client() -- caching
# ---------------------------------------------------------------------------


class TestClientCache:
    def test_equivalent_spellings_share_client(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        client_a = registry.get_client("/bcs")
        client_b = registry.get_client("https://trac.example.org/bcs")

        assert client_a is client_b

    def test_seed_default_is_reused(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})
        seeded = MagicMock()

        registry.seed_default(seeded)

        assert registry.get_client(None) is seeded
        assert registry.get_client("default") is seeded

    def test_two_identities_same_url_get_distinct_clients(self):
        """Ticket #102 gap 4: the cache key includes the password, so two
        identities sharing a URL never share a TracClient."""
        default = _default_config()
        registry = InstanceRegistry(default, {})
        alice = Identity(
            name="alice", username="alice", password="a-pw"
        )
        bob = Identity(name="bob", username="bob", password="b-pw")

        client_alice = registry.get_client(None, alice)
        client_bob = registry.get_client(None, bob)

        assert client_alice is not client_bob

    def test_same_identity_reuses_one_client(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})
        alice = Identity(
            name="alice", username="alice", password="a-pw"
        )

        client_a = registry.get_client(None, alice)
        client_b = registry.get_client("default", alice)

        assert client_a is client_b

    def test_no_identity_result_is_exactly_todays_client(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})
        seeded = MagicMock()
        registry.seed_default(seeded)

        assert registry.get_client(None, None) is seeded


# ---------------------------------------------------------------------------
# describe()
# ---------------------------------------------------------------------------


class TestClientCacheCap:
    """#283: the client cache is LRU-capped; the seeded default is pinned."""

    @pytest.fixture(autouse=True)
    def _small_cap(self, monkeypatch):
        monkeypatch.setattr(instances, "_MAX_CACHED_CLIENTS", 3)

    @staticmethod
    def _registry():
        return InstanceRegistry(_default_config(), {})

    def test_cache_never_exceeds_cap(self):
        registry = self._registry()
        for i in range(20):
            registry.get_client(f"/p{i}")
            assert len(registry._clients) <= 3
        assert len(registry._clients) == 3

    def test_lru_evicted_and_hit_refreshes_recency(self):
        registry = self._registry()
        a = registry.get_client("/a")
        b = registry.get_client("/b")
        c = registry.get_client("/c")
        assert registry.get_client("/a") is a
        registry.get_client("/d")

        assert registry.get_client("/a") is a
        assert registry.get_client("/c") is c
        assert registry.get_client("/b") is not b

    def test_evicted_client_closed_once_and_rebuilt(self, monkeypatch):
        registry = self._registry()
        first = registry.get_client("/a")
        closed = []
        monkeypatch.setattr(first, "close", lambda: closed.append(1))
        registry.get_client("/b")
        registry.get_client("/c")
        assert closed == []
        registry.get_client("/d")

        assert closed == [1]
        again = registry.get_client("/a")
        assert again is not first
        assert closed == [1]

    def test_seeded_default_is_pinned(self):
        registry = self._registry()
        seeded = MagicMock()
        registry.seed_default(seeded)
        for i in range(20):
            registry.get_client(f"/p{i}")

        assert len(registry._clients) == 3
        assert registry.get_client(None) is seeded
        seeded.close.assert_not_called()


class TestDescribe:
    def test_default_entry_present(self):
        default = _default_config()
        registry = InstanceRegistry(default, {})

        described = registry.describe()

        assert described[0]["name"] == "default"
        assert described[0]["is_default"] is True
        assert described[0]["url"] == default.trac_url

    def test_declared_entries_present(self):
        default = _default_config()
        declared = {"bcs": InstanceSpec(name="bcs", url="/bcs")}
        registry = InstanceRegistry(default, declared)

        names = [e["name"] for e in registry.describe()]

        assert "bcs" in names

    def test_never_includes_password(self):
        default = _default_config()
        declared = {
            "bcs": InstanceSpec(
                name="bcs", url="/bcs", password="secretpass"
            ),
        }
        registry = InstanceRegistry(default, declared)

        described = registry.describe()

        for entry in described:
            assert "password" not in entry
        assert not any(
            "secretpass" in str(v)
            for entry in described
            for v in entry.values()
        )

    def test_credentials_field_explicit_vs_inherited(self):
        default = _default_config()
        declared = {
            "explicit": InstanceSpec(
                name="explicit", url="/x", username="u", password="p"
            ),
            "inherited": InstanceSpec(name="inherited", url="/y"),
        }
        registry = InstanceRegistry(default, declared)

        described = {e["name"]: e for e in registry.describe()}

        assert described["explicit"]["credentials"] == "explicit"
        assert described["inherited"]["credentials"] == "inherited"


# ---------------------------------------------------------------------------
# load_declared_instances()
# ---------------------------------------------------------------------------


class TestLoadDeclaredInstances:
    def test_nothing_declared_returns_empty(self, monkeypatch):
        monkeypatch.delenv("TRAC_INSTANCES", raising=False)
        assert load_declared_instances() == {}

    def test_yaml_instances_section(self, monkeypatch):
        monkeypatch.delenv("TRAC_INSTANCES", raising=False)
        raw = {"instances": {"bcs": {"url": "/bcs"}}}

        with (
            patch(
                "trac_mcp_server.instances.discover_config_files",
                return_value=[Path("/fake/config.yml")],
            ),
            patch(
                "trac_mcp_server.instances.load_hierarchical_config",
                return_value=raw,
            ),
        ):
            declared = load_declared_instances()

        assert declared["bcs"].url == "/bcs"

    def test_trac_instances_env_file(self, tmp_path, monkeypatch):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text("instances:\n  bcs:\n    url: /bcs\n")
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))

        declared = load_declared_instances()

        assert declared["bcs"].url == "/bcs"

    def test_bare_mapping_shape_accepted(self, tmp_path, monkeypatch):
        """TRAC_INSTANCES may be a bare {name: {...}} mapping."""
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text("bcs:\n  url: /bcs\n")
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))

        declared = load_declared_instances()

        assert declared["bcs"].url == "/bcs"

    def test_env_file_wins_on_name_collision(
        self, tmp_path, monkeypatch
    ):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text(
            "instances:\n  bcs:\n    url: /bcs-from-env\n"
        )
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))
        raw = {"instances": {"bcs": {"url": "/bcs-from-yaml"}}}

        with (
            patch(
                "trac_mcp_server.instances.discover_config_files",
                return_value=[Path("/fake/config.yml")],
            ),
            patch(
                "trac_mcp_server.instances.load_hierarchical_config",
                return_value=raw,
            ),
        ):
            declared = load_declared_instances()

        assert declared["bcs"].url == "/bcs-from-env"


# ---------------------------------------------------------------------------
# Live reload (mtime-gated)
# ---------------------------------------------------------------------------


class TestMtimeReload:
    def test_reload_picks_up_new_instance(self, tmp_path, monkeypatch):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text("instances:\n  bcs:\n    url: /bcs\n")
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))

        default = _default_config()
        registry = InstanceRegistry(default, load_declared_instances())
        assert registry.declared_names() == ["bcs"]

        instances_file.write_text(
            "instances:\n  bcs:\n    url: /bcs\n  auto_pm:\n    url: /auto_pm\n"
        )
        # Force a distinct mtime regardless of filesystem timestamp granularity.
        bumped = instances_file.stat().st_mtime + 1
        os.utime(instances_file, (bumped, bumped))

        registry.resolve(None)  # any resolve() triggers the mtime check

        assert registry.declared_names() == ["auto_pm", "bcs"]

    def test_no_reload_when_unchanged(self, tmp_path, monkeypatch):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text("instances:\n  bcs:\n    url: /bcs\n")
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))

        default = _default_config()
        registry = InstanceRegistry(default, load_declared_instances())

        with patch(
            "trac_mcp_server.instances.load_declared_instances"
        ) as mock_reload:
            registry.resolve(None)
            registry.resolve("bcs")
            mock_reload.assert_not_called()


class TestFailedReloadKeepsLastGoodInstances:
    """Trac /trac_mcp_server #268 review: a reload that hits a load error
    must not turn every later call into that error. The previous
    declared instances stay, the error is logged once, and the next edit
    is picked up."""

    GOOD = "instances:\n  bcs:\n    url: /bcs\n"
    BAD = (
        "instances:\n  bcs:\n    url: /bcs\n"
        "  other:\n    url: /other\n    username: x\n"
        "    password: ''\n"
    )

    @staticmethod
    def _rewrite(path, body, step):
        path.write_text(body)
        bumped = path.stat().st_mtime + step
        os.utime(path, (bumped, bumped))

    def _registry(self, tmp_path, monkeypatch):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text(self.GOOD)
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))
        registry = InstanceRegistry(
            _default_config(), load_declared_instances()
        )
        return instances_file, registry

    def test_bad_reload_leaves_every_call_working(
        self, tmp_path, monkeypatch, caplog
    ):
        instances_file, registry = self._registry(tmp_path, monkeypatch)
        self._rewrite(instances_file, self.BAD, 1)

        with caplog.at_level(
            "ERROR", logger="trac_mcp_server.instances"
        ):
            default = registry.resolve(None)
            declared = registry.resolve("bcs")

        assert default.trac_url.endswith("/trac_mcp_server")
        assert declared.trac_url.endswith("/bcs")
        assert registry.declared_names() == ["bcs"]

    def test_error_is_logged_once_with_path_and_no_password(
        self, tmp_path, monkeypatch, caplog
    ):
        instances_file, registry = self._registry(tmp_path, monkeypatch)
        self._rewrite(
            instances_file,
            self.GOOD
            + "  other:\n    url: /other\n    password: pw-sentinel\n",
            1,
        )

        with caplog.at_level(
            "ERROR", logger="trac_mcp_server.instances"
        ):
            for _ in range(3):
                registry.resolve(None)

        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        text = errors[0].getMessage()
        assert str(instances_file) in text
        assert "own username" in text
        assert "pw-sentinel" not in text
        assert "pw-sentinel" not in caplog.text

    def test_fixing_the_file_is_picked_up(
        self, tmp_path, monkeypatch, caplog
    ):
        instances_file, registry = self._registry(tmp_path, monkeypatch)
        self._rewrite(instances_file, self.BAD, 1)
        with caplog.at_level(
            "ERROR", logger="trac_mcp_server.instances"
        ):
            registry.resolve(None)
        assert registry.declared_names() == ["bcs"]

        self._rewrite(
            instances_file,
            self.GOOD + "  auto_pm:\n    url: /auto_pm\n",
            2,
        )
        registry.resolve(None)

        assert registry.declared_names() == ["auto_pm", "bcs"]


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------


@pytest.mark.live
def test_live_ad_hoc_same_host_addressing():
    """Live: ad-hoc path addressing reaches the configured host.

    Requires --run-live and TRAC_URL/USERNAME/PASSWORD env vars. Uses the
    configured project's own path as the ad-hoc target -- this proves the
    resolution mechanics (host-join, credential inheritance, connection)
    without depending on a second project being reachable by this test
    user's credentials.
    """
    from urllib.parse import urlparse

    from trac_mcp_server.core.client import TracClient

    config = _default_config(
        trac_url=os.environ["TRAC_URL"],
        username=os.environ["TRAC_USERNAME"],
        password=os.environ["TRAC_PASSWORD"],
        insecure=os.environ.get("TRAC_INSECURE", "").lower()
        in ("1", "true", "yes"),
    )
    registry = InstanceRegistry(config, {})

    own_path = urlparse(config.trac_url).path
    client = registry.get_client(own_path)

    assert isinstance(client, TracClient)
    version = client.validate_connection()
    assert version


# ---------------------------------------------------------------------------
# Trac /trac_mcp_server #268: credentials inherit as a pair
# ---------------------------------------------------------------------------


class TestTracInstancesFileExplicitUsernameNeedsPassword:
    """The TRAC_INSTANCES loader applies the same refusal as the YAML
    model: an explicit username needs its own password."""

    @staticmethod
    def _load(tmp_path, monkeypatch, body: str):
        instances_file = tmp_path / "instances.yml"
        instances_file.write_text(body)
        monkeypatch.setenv("TRAC_INSTANCES", str(instances_file))
        return load_declared_instances()

    def test_username_with_empty_password_is_refused(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("UNSET_OTHER_PW", raising=False)
        with pytest.raises(ValueError) as excinfo:
            self._load(
                tmp_path,
                monkeypatch,
                "instances:\n  other:\n    url: /other\n"
                "    username: otheruser\n"
                "    password: ${UNSET_OTHER_PW}\n",
            )
        message = str(excinfo.value)
        assert "other" in message
        assert "instances.yml" in message
        assert "own password" in message

    def test_username_with_missing_password_is_refused(
        self, tmp_path, monkeypatch
    ):
        with pytest.raises(ValueError, match="own password"):
            self._load(
                tmp_path,
                monkeypatch,
                "other:\n  url: /other\n  username: otheruser\n",
            )

    def test_password_with_empty_username_is_refused(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("UNSET_OTHER_USER", raising=False)
        monkeypatch.setenv("OTHER_PW", "other-pw-sentinel")
        with pytest.raises(ValueError) as excinfo:
            self._load(
                tmp_path,
                monkeypatch,
                "instances:\n  other:\n    url: /other\n"
                "    username: ${UNSET_OTHER_USER}\n"
                "    password: ${OTHER_PW}\n",
            )
        message = str(excinfo.value)
        assert "other" in message
        assert "instances.yml" in message
        assert "own username" in message
        assert "other-pw-sentinel" not in message

    def test_password_with_missing_username_is_refused(
        self, tmp_path, monkeypatch
    ):
        with pytest.raises(ValueError, match="own username") as excinfo:
            self._load(
                tmp_path,
                monkeypatch,
                "other:\n  url: /other\n  password: other-pw-sentinel\n",
            )
        assert "other-pw-sentinel" not in str(excinfo.value)

    def test_username_with_password_is_accepted(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("OTHER_PW", "pw")
        declared = self._load(
            tmp_path,
            monkeypatch,
            "other:\n  url: /other\n  username: otheruser\n"
            "  password: ${OTHER_PW}\n",
        )
        assert declared["other"].username == "otheruser"
        assert declared["other"].password == "pw"

    def test_no_username_no_password_inherits(
        self, tmp_path, monkeypatch
    ):
        declared = self._load(
            tmp_path, monkeypatch, "other:\n  url: /other\n"
        )
        assert declared["other"].username is None
        assert declared["other"].password is None

    def test_error_never_carries_a_password_value(
        self, tmp_path, monkeypatch
    ):
        with pytest.raises(ValueError) as excinfo:
            self._load(
                tmp_path,
                monkeypatch,
                "good:\n  url: /good\n  username: g\n"
                "  password: hunter2-sentinel\n"
                "other:\n  url: /other\n  username: x\n",
            )
        assert "hunter2-sentinel" not in str(excinfo.value)


class TestSynthesizeInheritsCredentialsAsAPair:
    """``_synthesize`` takes username and password together: an explicit
    username never picks up the default account's password, and an
    inherited username always brings the default's password with it."""

    def test_username_without_password_never_gets_default_password(
        self,
    ):
        # Load validation makes this unreachable from config; a spec
        # built by hand bypasses it, so the pair rule is asserted on
        # _synthesize itself.
        default = _default_config(password="default-secret")
        declared = {
            "other": InstanceSpec(
                name="other",
                url="https://trac.example.org/other",
                username="other",
                password=None,
            )
        }
        registry = InstanceRegistry(default, declared)

        with pytest.raises(ValueError, match="password") as excinfo:
            registry.resolve("other")

        assert "default-secret" not in str(excinfo.value)

    def test_explicit_username_uses_its_own_password(self):
        registry = InstanceRegistry(
            _default_config(password="default-secret"), {}
        )

        config = registry._synthesize("/other", "other", "other-pw")

        assert (config.username, config.password) == (
            "other",
            "other-pw",
        )

    def test_no_username_inherits_both_from_default(self):
        registry = InstanceRegistry(
            _default_config(username="agent_rpc", password="secret"), {}
        )

        config = registry._synthesize("/other", None, None)

        assert (config.username, config.password) == (
            "agent_rpc",
            "secret",
        )

    def test_a_password_without_a_username_is_not_paired_with_the_default_username(
        self,
    ):
        registry = InstanceRegistry(
            _default_config(username="agent_rpc", password="secret"), {}
        )

        config = registry._synthesize("/other", None, "stray-pw")

        assert (config.username, config.password) == (
            "agent_rpc",
            "secret",
        )

    def test_identity_replaces_inherited_credentials_as_a_pair(self):
        registry = InstanceRegistry(
            _default_config(username="agent_rpc", password="secret"),
            {"bcs": InstanceSpec(name="bcs", url="/bcs")},
        )

        for name in (None, "bcs", "/adhoc"):
            config = registry.resolve(name, _SYNTH_IDENTITY)
            assert (config.username, config.password) == (
                "alice-trac",
                "alice-pw",
            ), name

    def test_declared_explicit_credentials_win_over_identity(self):
        registry = InstanceRegistry(
            _default_config(),
            {
                "other": InstanceSpec(
                    name="other",
                    url="/other",
                    username="otheruser",
                    password="otherpass",
                )
            },
        )

        config = registry.resolve("other", _SYNTH_IDENTITY)

        assert (config.username, config.password) == (
            "otheruser",
            "otherpass",
        )
