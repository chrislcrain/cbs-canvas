"""Read-only access to Canvas LMS, with Columbia CourseWorks as the default.

The client, the course scope and the plain functions import with httpx alone. The MCP
server needs the ``mcp`` extra, so ``build_server`` is imported only when asked for.
"""

from typing import TYPE_CHECKING, Any

from .api import Canvas
from .client import CanvasClient, CanvasConfig, CanvasError
from .scope import CourseScope

if TYPE_CHECKING:
    from .server import build_server

__all__ = [
    "Canvas",
    "CanvasClient",
    "CanvasConfig",
    "CanvasError",
    "CourseScope",
    "build_server",
]


def __getattr__(name: str) -> Any:
    if name == "build_server":
        try:
            from .server import build_server
        except ModuleNotFoundError as exc:
            raise ImportError(
                f"The MCP server needs the 'mcp' extra (missing {exc.name}): "
                "install cbs-canvas[mcp]."
            ) from exc
        return build_server
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
