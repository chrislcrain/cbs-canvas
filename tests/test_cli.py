from __future__ import annotations

import json

import httpx
import pytest

from cbs_canvas import cli
from cbs_canvas.client import CanvasError


@pytest.fixture
def canvas(monkeypatch):
    """Route every CLI request through a mock transport and record the calls."""
    requests: list[httpx.Request] = []
    routes: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=routes.get(request.url.path, []))

    monkeypatch.setenv("CANVAS_API_TOKEN", "tok")
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(**{**kw, "transport": transport}),
    )
    return routes, requests


def test_parse_params_builds_a_query_dict():
    assert cli._parse_params(["state=active"]) == {"state": "active"}


def test_parse_params_collects_repeats_into_a_list():
    assert cli._parse_params(["include[]=a", "include[]=b"]) == {"include": ["a", "b"]}


def test_bracket_syntax_stays_a_list_even_when_given_once():
    """Canvas ignores the scalar `include=x` form for array params."""
    assert cli._parse_params(["include[]=submission"]) == {"include": ["submission"]}


def test_parse_params_rejects_a_bare_flag():
    with pytest.raises(CanvasError, match="key=value"):
        cli._parse_params(["oops"])


def test_compact_flag_parses_before_the_subcommand():
    args = cli.build_parser().parse_args(["--compact", "courses"])
    assert args.compact is True


def test_compact_flag_parses_after_the_subcommand():
    """An agent will naturally write `cbs due --compact`; both positions must work."""
    args = cli.build_parser().parse_args(["due", "--compact"])
    assert args.compact is True


def test_compact_is_absent_rather_than_false_when_not_given():
    args = cli.build_parser().parse_args(["courses"])
    assert getattr(args, "compact", False) is False


def test_courses_command_prints_trimmed_json(canvas, capsys):
    routes, _ = canvas
    routes["/api/v1/courses"] = [{"id": 1, "name": "Intro Astronomy", "blueprint": False}]

    assert cli.main(["courses", "--compact"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == [{"id": 1, "name": "Intro Astronomy"}]


def test_get_command_forwards_repeated_params(canvas, capsys):
    routes, requests = canvas
    routes["/api/v1/courses/1/assignments"] = []

    assert cli.main(["get", "/courses/1/assignments", "-p", "include[]=submission"]) == 0
    assert requests[0].url.params.get_list("include[]") == ["submission"]


def test_get_command_rejects_an_off_host_path(canvas, capsys):
    assert cli.main(["get", "https://evil.example/x"]) == 1
    assert "absolute URL" in capsys.readouterr().err


def test_due_command_filters_to_the_window_and_drops_submitted(canvas, capsys, monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setattr(cli.bulk, "utcnow", lambda: datetime(2026, 8, 21, tzinfo=UTC))
    routes, _ = canvas
    routes["/api/v1/courses"] = [{"id": 1, "course_code": "ASTR101", "name": "Astro"}]
    routes["/api/v1/courses/1/assignments"] = [
        {"id": 1, "name": "In window", "due_at": "2026-08-25T00:00:00Z"},
        {"id": 2, "name": "Out of window", "due_at": "2026-12-01T00:00:00Z"},
        {"id": 3, "name": "Undated"},
        {
            "id": 4,
            "name": "Already submitted",
            "due_at": "2026-08-26T00:00:00Z",
            "submission": {"submitted_at": "2026-08-20T00:00:00Z"},
        },
    ]

    assert cli.main(["due", "--days", "14", "--compact"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["assignment"] for r in rows] == ["In window"]


def test_due_command_can_include_submitted_work(canvas, capsys, monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setattr(cli.bulk, "utcnow", lambda: datetime(2026, 8, 21, tzinfo=UTC))
    routes, _ = canvas
    routes["/api/v1/courses"] = [{"id": 1, "course_code": "ASTR101"}]
    routes["/api/v1/courses/1/assignments"] = [
        {
            "id": 4,
            "name": "Already submitted",
            "due_at": "2026-08-26T00:00:00Z",
            "submission": {"submitted_at": "2026-08-20T00:00:00Z"},
        }
    ]

    assert cli.main(["due", "--all-states", "--compact"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
