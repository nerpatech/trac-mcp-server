"""The converters package must not shadow its own submodules (Trac #300)."""

import importlib
import pkgutil
import types

import trac_mcp_server.converters as pkg


def test_markdown_to_tracwiki_resolves_to_the_module():
    import trac_mcp_server.converters.markdown_to_tracwiki as m

    assert isinstance(m, types.ModuleType)
    assert callable(m.markdown_to_tracwiki)


def test_no_reexport_shadows_a_submodule():
    importlib.import_module(
        "trac_mcp_server.converters.markdown_to_tracwiki"
    )
    for info in pkgutil.iter_modules(pkg.__path__):
        attr = getattr(pkg, info.name, None)
        assert attr is None or isinstance(attr, types.ModuleType), (
            info.name
        )
