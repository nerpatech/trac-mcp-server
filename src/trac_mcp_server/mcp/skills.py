"""The MCP skills this server ships (Trac /trac_mcp_server #340).

The files are in ``trac_mcp_server/skills/``, one directory per skill.
They are read once, at import: a wheel or a binary built without them
fails at once, ``--version`` included, instead of serving no skill.
"""

from collections.abc import Callable
from pathlib import Path

from mcp.extensions.skills.catalog import SkillCatalog
from mcp.extensions.skills.server import Skills
from mcp.server import ServerRequestContext

_CATALOG = SkillCatalog(
    Path(__file__).resolve().parent.parent / "skills"
)
_NONE = SkillCatalog()


def skills_extension(served: Callable[[], bool]) -> Skills:
    """The Skills extension. ``served`` is asked on each request; when it
    says no, the catalog of that request is empty."""

    async def get_catalog(ctx: ServerRequestContext) -> SkillCatalog:
        return _CATALOG if served() else _NONE

    return Skills(get_catalog=get_catalog)
