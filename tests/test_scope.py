"""Excluded courses: never read, and absent from every list that spans courses."""

import httpx
import pytest
from fastmcp import Client

from cbs_canvas import Canvas, CanvasClient, CanvasConfig, CourseScope, build_server
from cbs_canvas.client import CanvasError

CONFIG = CanvasConfig(token="canvas-tok")
COURSES = [
    {"id": 1, "name": "Intro Astronomy", "course_code": "ASTR101"},
    {"id": 7, "name": "Astronomy Placement Exam Site", "course_code": "Placement"},
    {"id": 8, "name": "Career Shell", "course_code": "ORIENTATION-2030"},
]
ROUTES = {
    "/api/v1/courses": COURSES,
    "/api/v1/courses/1/assignments": [
        {"id": 10, "name": "Problem Set 1", "due_at": "2030-01-05T00:00:00Z"}
    ],
    "/api/v1/courses/7/assignments": [
        {"id": 70, "name": "Placement Exam", "due_at": "2030-01-04T00:00:00Z"}
    ],
    "/api/v1/users/self/todo": [
        {"type": "submitting", "course_id": 1, "assignment": {"id": 10, "name": "Problem Set 1"}},
        {"type": "submitting", "course_id": 7, "assignment": {"id": 70, "name": "Placement Exam"}},
    ],
    "/api/v1/users/self/enrollments": [
        {"course_id": 1, "grades": {"current_score": 90.0}},
        {"course_id": 7, "grades": {"current_score": 10.0}},
    ],
    "/api/v1/planner/items": [
        {"context_type": "Course", "context_id": 7, "plannable_id": 70},
        {"context_type": "Course", "course_id": 1, "plannable_id": 10},
    ],
    "/api/v1/calendar_events": [
        {"id": 1, "context_code": "course_7"},
        {"id": 2, "context_code": "course_1"},
        {"id": 3, "context_code": "user_5"},
    ],
}


def _transport(seen: list | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        return httpx.Response(200, json=ROUTES.get(request.url.path, []))

    return httpx.MockTransport(handler)


def _client(scope: CourseScope | None, seen: list | None = None) -> CanvasClient:
    return CanvasClient(CONFIG, transport=_transport(seen), scope=scope)


def test_words_come_from_the_environment_and_match_any_case():
    scope = CourseScope.from_env({"CANVAS_EXCLUDE_COURSES": " Placement , ,orientation"})
    assert scope.exclude == ("placement", "orientation")
    assert scope.excludes(COURSES[1]) and scope.excludes(COURSES[2])
    assert not scope.excludes(COURSES[0])
    assert not CourseScope.from_env({})


async def test_without_a_scope_nothing_changes_and_no_extra_request_is_made():
    seen: list[str] = []
    for scope in (None, CourseScope()):
        client = _client(scope, seen)
        assert await client.paginate("/courses") == COURSES
        assert len(await client.paginate("/users/self/todo")) == 2
        assert await client.excluded_course_ids() == frozenset()
        await client.aclose()
    assert seen.count("/api/v1/courses") == 2


async def test_an_excluded_course_cannot_be_read_by_id():
    seen: list[str] = []
    client = _client(CourseScope(["placement"]), seen)
    for call in (
        client.get("/courses/7"),
        client.paginate("/courses/7/assignments"),
        client.get("/courses/7/files/3"),
        client.paginate("/announcements", {"context_codes": ["course_1", "course_7"]}),
        client.get("/planner/items?context_codes[]=course_7"),
        client.download("https://courseworks2.columbia.edu/courses/7/files/3/download"),
    ):
        with pytest.raises(CanvasError, match="Course 7 is excluded"):
            await call
    assert not [p for p in seen if "/7" in p or p.endswith("announcements")]
    assert (await client.paginate("/courses/1/assignments"))[0]["id"] == 10
    await client.aclose()


async def test_rows_of_an_excluded_course_are_dropped_from_shared_lists():
    client = _client(CourseScope(["placement"]))
    assert [c["id"] for c in await client.paginate("/courses")] == [1, 8]
    assert [t["course_id"] for t in await client.paginate("/users/self/todo")] == [1]
    assert [e["course_id"] for e in await client.get("/users/self/enrollments")] == [1]
    assert [p["plannable_id"] for p in await client.paginate("/planner/items")] == [10]
    assert [e["id"] for e in await client.paginate("/calendar_events")] == [2, 3]
    await client.aclose()


async def test_the_course_list_is_looked_up_once_per_scope_and_shared():
    seen: list[str] = []
    scope = CourseScope(["placement"])
    for _ in range(3):
        client = _client(scope, seen)
        await client.paginate("/users/self/todo")
        await client.aclose()
    assert seen.count("/api/v1/courses") == 1
    stale = CourseScope(["placement"], ttl=0)
    for _ in range(2):
        client = _client(stale, seen)
        await client.paginate("/users/self/todo")
        await client.aclose()
    assert seen.count("/api/v1/courses") == 3


async def test_a_failed_lookup_stops_the_read_instead_of_ignoring_the_scope():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/courses":
            return httpx.Response(500, json={"message": "down"})
        return httpx.Response(200, json=ROUTES.get(request.url.path, []))

    client = CanvasClient(
        CONFIG, transport=httpx.MockTransport(handler), scope=CourseScope(["placement"])
    )
    with pytest.raises(CanvasError):
        await client.paginate("/users/self/todo")
    await client.aclose()


async def test_the_functions_and_the_tools_share_the_scope(monkeypatch):
    from datetime import UTC, datetime

    from cbs_canvas import bulk

    monkeypatch.setattr(bulk, "utcnow", lambda: datetime(2030, 1, 1, tzinfo=UTC))
    scope = CourseScope(["placement"])
    canvas = Canvas(CONFIG, scope=scope, transport=lambda upstream: _transport())
    assert [c["id"] for c in await canvas.courses()] == [1, 8]
    assert [r["assignment"] for r in await canvas.due_soon(days=14)] == ["Problem Set 1"]
    assert [r["course_id"] for r in await canvas.grades_summary()] == [1]
    assert len(await canvas.todo()) == 1

    server = build_server(CONFIG, scope=scope, transport=lambda upstream: _transport())
    async with Client(server) as client:
        assert (await client.call_tool("due_soon", {"days": 14})).data == await canvas.due_soon(14)
        assert (await client.call_tool("list_todo", {})).data == await canvas.todo()
        refused = await client.call_tool("canvas_get", {"path": "/courses/7/assignments"})
        assert "excluded" in refused.data["error"]
        found = await client.call_tool("find_assignments", {"query": "exam"})
        assert found.data == []


async def test_the_tools_without_a_scope_still_see_every_course(monkeypatch):
    from datetime import UTC, datetime

    from cbs_canvas import bulk

    monkeypatch.setattr(bulk, "utcnow", lambda: datetime(2030, 1, 1, tzinfo=UTC))
    server = build_server(CONFIG, transport=lambda upstream: _transport())
    async with Client(server) as client:
        due = (await client.call_tool("due_soon", {"days": 14})).data
    assert [r["assignment"] for r in due] == ["Placement Exam", "Problem Set 1"]
