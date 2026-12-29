"""Read-only MCP server for Canvas LMS, with Columbia CourseWorks as the default."""

from .api import Canvas
from .client import CanvasClient, CanvasConfig, CanvasError
from .scope import CourseScope
from .server import build_server

__all__ = [
    "Canvas",
    "CanvasClient",
    "CanvasConfig",
    "CanvasError",
    "CourseScope",
    "build_server",
]
