"""The MCP tools, called through an in-memory client."""

import json

import httpx
from fastmcp import Client, FastMCP

from cbs_canvas import CanvasConfig, build_server

CONFIG = CanvasConfig(token="canvas-tok")


def _build(handler, **kw) -> FastMCP:
    return build_server(CONFIG, transport=lambda upstream: httpx.MockTransport(handler), **kw)


def _server(routes: dict, seen: list | None = None) -> FastMCP:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=routes.get(request.url.path, []))

    return _build(handler)


async def test_every_tool_is_read_only_unless_a_downloads_folder_is_set(tmp_path):
    async with Client(build_server(CONFIG)) as client:
        hosted = await client.list_tools()
    assert all(t.annotations.readOnlyHint for t in hosted)
    async with Client(build_server(CONFIG, downloads=tmp_path)) as client:
        local = await client.list_tools()
    extra = {t.name: t for t in local if t.name not in {h.name for h in hosted}}
    assert list(extra) == ["save_file"]
    assert extra["save_file"].annotations.readOnlyHint is False


async def test_tools_call_canvas_with_bearer_on_the_v1_api():
    seen: list[httpx.Request] = []
    async with Client(_server({"/api/v1/courses": []}, seen)) as client:
        await client.call_tool("list_courses", {})
    assert seen[0].headers.get("authorization") == "Bearer canvas-tok"
    assert seen[0].url.host == "courseworks2.columbia.edu"
    assert seen[0].url.path == "/api/v1/courses"


async def test_list_courses_returns_trimmed_records():
    routes = {
        "/api/v1/courses": [
            {
                "id": 1,
                "name": "Intro Astronomy",
                "course_code": "ASTR101",
                "term": {"name": "Fall 2030"},
                "enrollments": [{"type": "student", "computed_current_score": 80.5}],
                "blueprint": False,
                "calendar": {"ics": "noise"},
            }
        ]
    }
    async with Client(_server(routes)) as client:
        result = await client.call_tool("list_courses", {})
    assert result.data == [
        {
            "id": 1,
            "name": "Intro Astronomy",
            "course_code": "ASTR101",
            "term": "Fall 2030",
            "current_grade": {"computed_current_score": 80.5},
        }
    ]


async def test_due_soon_fans_out_and_filters_to_the_window(monkeypatch):
    from datetime import UTC, datetime

    from cbs_canvas import bulk

    monkeypatch.setattr(bulk, "utcnow", lambda: datetime(2026, 8, 21, tzinfo=UTC))
    routes = {
        "/api/v1/courses": [{"id": 1, "course_code": "ASTR101"}],
        "/api/v1/courses/1/assignments": [
            {"id": 1, "name": "In window", "due_at": "2026-08-25T00:00:00Z"},
            {"id": 2, "name": "Too far out", "due_at": "2026-12-01T00:00:00Z"},
            {"id": 3, "name": "Undated"},
            {
                "id": 4,
                "name": "Already submitted",
                "due_at": "2026-08-26T00:00:00Z",
                "submission": {"submitted_at": "2026-08-20T00:00:00Z"},
            },
        ],
    }
    async with Client(_server(routes)) as client:
        result = await client.call_tool("due_soon", {"days": 14})
    assert [r["assignment"] for r in result.data] == ["In window"]


async def test_grades_summary_joins_course_names():
    routes = {
        "/api/v1/courses": [{"id": 1, "course_code": "ASTR101"}],
        "/api/v1/users/self/enrollments": [
            {"id": 2, "course_id": 1, "grades": {"current_score": 80.5, "current_grade": "B-"}}
        ],
    }
    async with Client(_server(routes)) as client:
        result = await client.call_tool("grades_summary", {})
    assert result.data == [
        {"course": "ASTR101", "course_id": 1, "score": 80.5, "grade": "B-"}
    ]


async def test_announcements_build_canvas_context_codes():
    seen: list[httpx.Request] = []
    async with Client(_server({"/api/v1/announcements": []}, seen)) as client:
        await client.call_tool("list_announcements", {"course_ids": [11, 22]})
    assert seen[0].url.params.get_list("context_codes[]") == ["course_11", "course_22"]


async def test_bad_bucket_surfaces_as_data_not_an_exception():
    async with Client(_server({})) as client:
        result = await client.call_tool(
            "list_assignments", {"course_id": 1, "bucket": "whenever"}
        )
    assert "bucket must be one of" in result.data[0]["error"]


async def test_canvas_get_cannot_be_pointed_at_another_host():
    """The escape hatch must not become a token-exfiltration primitive."""
    async with Client(_server({})) as client:
        result = await client.call_tool("canvas_get", {"path": "https://evil.example/collect"})
    assert "absolute URL" in result.data["error"]


async def test_no_tool_can_issue_a_write():
    """GET-only is the server's core safety property; assert it end-to-end."""
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(200, json=[])

    server = _build(handler)
    async with Client(server) as client:
        tools = await client.list_tools()
        for tool in tools:
            if tool.name in ("list_courses", "list_todo", "grades_summary"):
                await client.call_tool(tool.name, {})
    assert methods and set(methods) == {"GET"}


async def test_get_file_mints_a_fresh_url_and_ignores_a_pasted_verifier(monkeypatch):
    """A pasted ?verifier= expires within a day, so the tool must re-mint."""
    routes = {
        "/api/v1/files/12345678": {
            "id": 12345678,
            "display_name": "02Syll101Fall2030.pdf",
            "content-type": "text/plain",
        },
        "/api/v1/files/12345678/public_url": {"public_url": "https://cdn.example/fresh"},
    }
    downloaded: list[str] = []

    async def fake_download(url, **kw):
        downloaded.append(url)
        return b"syllabus body"

    monkeypatch.setattr("cbs_canvas.files.download_unauthenticated", fake_download)
    async with Client(_server(routes)) as client:
        result = await client.call_tool(
            "get_file",
            {"file": "https://courseworks2.columbia.edu/files/12345678/download?verifier=stale"},
        )
    assert downloaded == ["https://cdn.example/fresh"]
    assert result.data["text"] == "syllabus body"
    assert result.data["filename"] == "02Syll101Fall2030.pdf"


async def test_get_file_surfaces_a_bad_reference_as_data():
    async with Client(_server({})) as client:
        result = await client.call_tool("get_file", {"file": "https://example.com/nope"})
    assert "Could not find a Canvas file id" in result.data["error"]


async def test_course_todo_follows_the_syllabus_to_a_case_file(monkeypatch):
    """The point of the tool: work hidden in a PDF the syllabus merely names."""
    routes = {
        "/api/v1/courses": [{"id": 1, "course_code": "BOTN", "name": "Botany"}],
        "/api/v1/courses/1": {"id": 1, "syllabus_body": "<p>schedule</p>"},
        "/api/v1/courses/1/assignments": [
            {"id": 7, "name": "Problem Set 1", "due_at": "2026-08-25T00:00:00Z"}
        ],
        "/api/v1/courses/1/files": [
            {"id": 100, "display_name": "02Syllabus.pdf"},
            {"id": 200, "display_name": "01Harbor.pdf"},
        ],
    }
    bodies = {
        100: b"Session 2. Case: Harbor. Prepare a report.",
        200: b"Prepare a summary report.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/public_url"):
            fid = int(path.split("/")[-2])
            return httpx.Response(200, json={"public_url": f"https://cdn.example/{fid}"})
        if path.startswith("/api/v1/files/"):
            fid = int(path.rsplit("/", 1)[-1])
            name = "02Syllabus.pdf" if fid == 100 else "01Harbor.pdf"
            return httpx.Response(200, json={"id": fid, "display_name": name,
                                             "content-type": "text/plain"})
        return httpx.Response(200, json=routes.get(path, []))

    async def fake_download(url, **kw):
        return bodies[int(url.rsplit("/", 1)[-1])]

    monkeypatch.setattr("cbs_canvas.files.download_unauthenticated", fake_download)
    monkeypatch.setattr(
        "cbs_canvas.bulk.utcnow",
        lambda: __import__("datetime").datetime(2026, 8, 21, tzinfo=__import__("datetime").UTC),
    )
    server = _build(handler)
    async with Client(server) as client:
        result = await client.call_tool("course_todo", {"course": "botan", "days": 14})

    out = result.data[0]
    assert out["course"] == "BOTN"
    assert [a["assignment"] for a in out["upcoming_assignments"]] == ["Problem Set 1"]
    read = out["referenced_files"]
    assert [f["filename"] for f in read] == ["01Harbor.pdf"]
    assert "summary report" in read[0]["text"]
    assert read[0]["why"] == "named in the syllabus"


async def test_course_todo_reports_an_unknown_course_as_data():
    async with Client(_server({"/api/v1/courses": [{"id": 1, "course_code": "BOTN"}]})) as client:
        result = await client.call_tool("course_todo", {"course": "basket weaving"})
    assert "No active course matching" in result.data[0]["error"]


# --- download_file: bytes, not text ----------------------------------------------


def _download_server(seen: list, body: bytes = b"%PDF-1.4 bytes") -> FastMCP:
    """Canvas's /download answers 302 to a pre-signed CDN link."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "courseworks2.columbia.edu":
            return httpx.Response(
                302, headers={"location": "https://cdn.inscloudgate.net/files/u/Slides.pdf?token=x"}
            )
        return httpx.Response(
            200,
            content=body,
            headers={
                "content-type": "application/pdf; charset=binary",
                "content-disposition": 'attachment; filename="Week 1 Slides.pdf"',
            },
        )

    return _build(handler)


async def test_download_file_sends_the_token_to_canvas_and_strips_it_on_the_cdn_hop():
    import base64

    seen: list[httpx.Request] = []
    async with Client(_download_server(seen)) as client:
        result = await client.call_tool(
            "download_file",
            {"url": "https://courseworks2.columbia.edu/files/9/download?download_frd=1&verifier=v"},
        )

    assert [r.url.host for r in seen] == ["courseworks2.columbia.edu", "cdn.inscloudgate.net"]
    assert seen[0].headers["authorization"] == "Bearer canvas-tok"
    assert "authorization" not in seen[1].headers

    summary, resource = result.content
    assert json.loads(summary.text) == {
        "filename": "Week 1 Slides.pdf",
        "content_type": "application/pdf",
        "size_bytes": 14,
        "source": "https://cdn.inscloudgate.net/files/u/Slides.pdf",  # token never echoed
    }
    assert resource.type == "resource"
    assert resource.resource.mimeType == "application/pdf"
    assert base64.b64decode(resource.resource.blob) == b"%PDF-1.4 bytes"


async def test_download_file_accepts_a_bare_id():
    seen: list[httpx.Request] = []
    async with Client(_download_server(seen)) as client:
        await client.call_tool("download_file", {"url": "9"})
    assert str(seen[0].url) == "https://courseworks2.columbia.edu/files/9/download?download_frd=1"


async def test_download_file_cannot_be_pointed_at_another_host():
    seen: list[httpx.Request] = []
    async with Client(_download_server(seen)) as client:
        result = await client.call_tool("download_file", {"url": "https://evil.example/files/9/download"})
    assert seen == []
    assert "must be on https://courseworks2.columbia.edu" in result.content[0].text


async def test_download_file_cannot_open_other_canvas_pages():
    seen: list[httpx.Request] = []
    async with Client(_download_server(seen)) as client:
        result = await client.call_tool(
            "download_file", {"url": "https://courseworks2.columbia.edu/login/session_token"}
        )
    assert seen == []
    assert "Not a Canvas file" in result.content[0].text


async def test_save_file_writes_inside_the_downloads_folder(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"x", headers={"content-disposition": 'attachment; filename="../a.txt"'}
        )

    root = tmp_path / "downloads"
    async with Client(_build(handler, downloads=root)) as client:
        saved = (await client.call_tool("save_file", {"file": "5", "folder": "Astronomy"})).data
        refused = (await client.call_tool("save_file", {"file": "5", "folder": "../.."})).data
    assert saved["saved_to"] == str((root / "Astronomy" / "a.txt").resolve())
    assert "inside the downloads folder" in refused["error"]
    assert not (tmp_path / "a.txt").exists()
