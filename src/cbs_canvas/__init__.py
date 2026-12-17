"""Read-only MCP server for Canvas LMS, with Columbia CourseWorks as the default."""

from .client import CanvasConfig, CanvasError
from .server import build_server

__all__ = ["CanvasConfig", "CanvasError", "build_server"]
