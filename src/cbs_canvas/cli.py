"""Command-line access to the same Canvas client the MCP tools use.

This is the "code mode" half of the project. The MCP tools answer known questions
cheaply; for open-ended analysis an agent is better off writing a script, filtering
in code, and printing only the result — so nothing but the answer reaches its
context. Every command prints JSON to stdout, ready to pipe into jq.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from . import bulk
from . import formatting as fmt
from .client import CanvasClient, CanvasConfig, CanvasError
from .scope import CourseScope


def _parse_params(pairs: list[str]) -> dict[str, Any]:
    """Turn repeated ``-p key=value`` flags into a query dict.

    A key given more than once collects into a list, which the client renders as
    Canvas's ``key[]=a&key[]=b`` form.
    """
    params: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise CanvasError(f"--param expects key=value, got {pair!r}")
        # `include[]=x` must stay a list even when given once — Canvas ignores the
        # scalar `include=x` form for array parameters.
        is_array = key.endswith("[]")
        key = key.removesuffix("[]")
        if key in params:
            existing = params[key]
            params[key] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            params[key] = [value] if is_array else value
    return params


async def _run(args: argparse.Namespace) -> Any:
    config = CanvasConfig.from_env()
    client = CanvasClient(config, scope=CourseScope.from_env())
    try:
        if args.command == "get":
            params = _parse_params(args.param)
            if args.all:
                return await client.paginate(args.path, params, limit=args.limit)
            return await client.get(args.path, params)

        if args.command == "courses":
            raw = await client.paginate(
                "/courses",
                {
                    "include": ["term", "teachers", "total_scores"],
                    "enrollment_type": "student",
                    "enrollment_state": "active",
                },
                limit=100,
            )
            return [fmt.course(c) for c in raw if isinstance(c, dict)]

        if args.command == "due":
            start, end = bulk.window(args.days)
            courses = await client.paginate(
                "/courses", {"enrollment_type": "student", "enrollment_state": "active"}, limit=100
            )

            async def fetch(course: dict[str, Any]):
                raw = await client.paginate(
                    f"/courses/{course['id']}/assignments",
                    {"include": ["submission"], "order_by": "due_at"},
                    limit=100,
                )
                return course, [fmt.assignment(a) for a in raw if isinstance(a, dict)]

            rows = []
            for result in await bulk.fan_out([c for c in courses if isinstance(c, dict)], fetch):
                if result is None:
                    continue
                course, assignments = result
                for assignment in assignments:
                    if not bulk.due_between(assignment, start, end):
                        continue
                    if not args.all_states and bulk.is_submitted(assignment):
                        continue
                    rows.append(bulk.due_row(fmt.course(course), assignment))
            return sorted(rows, key=lambda r: r["due_at"])

        raise CanvasError(f"Unknown command {args.command!r}")
    finally:
        await client.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cbs",
        description="Read-only CLI for Columbia CourseWorks. Prints JSON to stdout.",
        epilog=(
            "examples:\n"
            "  cbs courses\n"
            "  cbs due --days 30\n"
            "  cbs get /courses/12345/assignments -p include[]=submission --all\n"
            "  cbs due --days 30 | jq -r '.[] | select(.points_possible > 10) | .assignment'"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Shared so --compact parses either before or after the subcommand; SUPPRESS keeps
    # the subparser from overwriting a value already set at the top level.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--compact",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit one-line JSON.",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit one-line JSON.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("courses", parents=[common], help="List active courses with grades.")

    due = sub.add_parser("due", parents=[common], help="Assignments due across all courses.")
    due.add_argument("--days", type=int, default=14, help="Look-ahead window (default 14).")
    due.add_argument("--all-states", action="store_true", help="Include already-submitted work.")

    get = sub.add_parser("get", parents=[common], help="GET any /api/v1 path.")
    get.add_argument("path", help="Path relative to /api/v1, e.g. /courses/123/modules")
    get.add_argument(
        "-p", "--param", action="append", default=[], help="Query param as key=value (repeatable)."
    )
    get.add_argument("--all", action="store_true", help="Follow pagination.")
    get.add_argument("--limit", type=int, default=100, help="Max records when paginating.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = asyncio.run(_run(args))
    except CanvasError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    indent = None if getattr(args, "compact", False) else 2
    print(json.dumps(result, indent=indent, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
