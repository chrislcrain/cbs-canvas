"""Run the server on this computer, over stdio."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .client import CanvasConfig, CanvasError
from .scope import CourseScope
from .server import build_server


def main() -> None:
    # httpx logs full request URLs at INFO, which would put them in the client's log.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        config = CanvasConfig.from_env()
        folder = os.environ.get("CANVAS_DOWNLOAD_DIR", "").strip()
        server = build_server(
            config,
            downloads=Path(folder).expanduser() if folder else None,
            scope=CourseScope.from_env(),
        )
    except CanvasError as exc:
        sys.exit(f"cbs-canvas: {exc}")
    server.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
