"""The MCP tools. ``build_server`` is used both locally and by a host that mounts it.

Locally, ``python -m cbs_canvas`` serves it over stdio. Another server can
import ``build_server``, pass its own settings, and serve the result over HTTP behind
its own sign-in. Nothing here authenticates callers.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from mcp.types import BlobResourceContents, EmbeddedResource

from . import bulk
from . import files as filelib
from . import formatting as fmt
from . import references as ref
from .client import CanvasClient, CanvasConfig, CanvasError

READ_ONLY = {"readOnlyHint": True, "openWorldHint": True}


def build_server(
    config: CanvasConfig,
    *,
    name: str = "cbs-canvas",
    downloads: Path | None = None,
    transport: Callable[[str], httpx.AsyncBaseTransport] | None = None,
) -> FastMCP:
    """Build the server.

    ``downloads`` adds a ``save_file`` tool that can write inside that folder. Leave it
    out when hosting: the caller cannot see the host's disk. ``transport`` is called with
    "canvas" or "canvas_files" for each HTTP client, for metrics or tests.
    """

    def _transport(upstream: str) -> httpx.AsyncBaseTransport | None:
        return transport(upstream) if transport else None

    def _client() -> CanvasClient:
        # One client per call: a pooled one held open across an idle server is a leak.
        return CanvasClient(config, transport=_transport("canvas"))

    async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
        client = _client()
        try:
            return await client.get(path, params)
        finally:
            await client.aclose()

    async def _paginate(
        path: str, params: dict[str, Any] | None = None, limit: int | None = None
    ) -> list[Any]:
        client = _client()
        try:
            return await client.paginate(path, params, limit=limit)
        finally:
            await client.aclose()

    async def _courses(include_grades: bool = False) -> list[dict[str, Any]]:
        include = ["term", "teachers"] + (["total_scores"] if include_grades else [])
        raw = await _paginate(
            "/courses",
            {
                "include": include,
                "enrollment_type": "student",
                "enrollment_state": "active",
            },
            limit=100,
        )
        return [fmt.course(c) for c in raw if isinstance(c, dict)]

    mcp = FastMCP(
        name,
        instructions=(
            "Read-only access to Columbia CourseWorks (Canvas LMS) for a student. "
            "Course ids come from list_courses. Timestamps are ISO-8601 UTC. "
            "READING FILES: to read the contents of any course file -- syllabus, "
            "slides, reading, handout, PDF, Word or Excel document -- you MUST call "
            "get_file. Never use web_fetch, the browser tool, or any other HTTP fetch "
            "on a courseworks2.columbia.edu link: those URLs require authentication, "
            "any ?verifier= token in them expires within a day, and Claude blocks "
            "web_fetch on URLs that came from a tool call, so it will fail. This "
            "applies whether the link came from a tool result or the user pasted it "
            "into the conversation. get_file accepts a file id, a /files/<id> path, "
            "or a pasted URL, and returns the extracted text. To get a file's raw "
            "BYTES -- for a format get_file cannot read -- call download_file."
        ),
    )

    @mcp.tool(annotations=READ_ONLY)
    async def list_courses(include_grades: bool = True) -> list[dict]:
        """List the courses you are enrolled in, with your current grade in each.

        Args:
            include_grades: Include your current score/grade per course.
        """
        return await _courses(include_grades=include_grades)

    @mcp.tool(annotations=READ_ONLY)
    async def get_course(course_id: int) -> dict:
        """Get one course's details, including its syllabus when present.

        Args:
            course_id: Canvas course id, from list_courses.
        """
        raw = await _get(
            f"/courses/{course_id}", {"include": ["term", "teachers", "syllabus_body"]}
        )
        out = fmt.course(raw)
        if syllabus := fmt.html_to_text(raw.get("syllabus_body"), limit=6000):
            out["syllabus"] = syllabus
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def list_assignments(
        course_id: int, bucket: str | None = None, limit: int = 50
    ) -> list[dict]:
        """List a course's assignments with your own submission status on each.

        Args:
            course_id: Canvas course id.
            bucket: Optional filter — upcoming, unsubmitted, past, overdue, undated, future.
            limit: Max assignments to return.
        """
        params: dict[str, Any] = {"include": ["submission"], "order_by": "due_at"}
        if bucket:
            allowed = {"upcoming", "unsubmitted", "past", "overdue", "undated", "future"}
            if bucket not in allowed:
                return [{"error": f"bucket must be one of {sorted(allowed)}, got {bucket!r}"}]
            params["bucket"] = bucket
        raw = await _paginate(f"/courses/{course_id}/assignments", params, limit=limit)
        return [fmt.assignment(a) for a in raw if isinstance(a, dict)]

    @mcp.tool(annotations=READ_ONLY)
    async def get_assignment(course_id: int, assignment_id: int) -> dict:
        """Get one assignment in full, including description and your submission.

        Args:
            course_id: Canvas course id.
            assignment_id: Canvas assignment id.
        """
        raw = await _get(
            f"/courses/{course_id}/assignments/{assignment_id}", {"include": ["submission"]}
        )
        return fmt.assignment(raw)

    @mcp.tool(annotations=READ_ONLY)
    async def get_my_submission(course_id: int, assignment_id: int) -> dict:
        """Get your submission for an assignment: grade, rubric, instructor comments.

        Args:
            course_id: Canvas course id.
            assignment_id: Canvas assignment id.
        """
        raw = await _get(
            f"/courses/{course_id}/assignments/{assignment_id}/submissions/self",
            {"include": ["submission_comments", "rubric_assessment", "assignment"]},
        )
        out = fmt.submission(raw)
        if assignment := raw.get("assignment"):
            out["assignment_name"] = assignment.get("name")
            out["points_possible"] = assignment.get("points_possible")
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def due_soon(days: int = 14, include_submitted: bool = False) -> list[dict]:
        """What is due across ALL your courses in the next N days, as one flat list.

        Prefer this over calling list_assignments once per course: it fans out
        server-side and returns only assignments in the window, sorted by due date.

        Args:
            days: How far ahead to look.
            include_submitted: Include work already submitted or graded.
        """
        start, end = bulk.window(days)
        courses = await _courses()

        async def fetch(course: dict[str, Any]):
            raw = await _paginate(
                f"/courses/{course['id']}/assignments",
                {"include": ["submission"], "order_by": "due_at"},
                limit=100,
            )
            return course, [fmt.assignment(a) for a in raw if isinstance(a, dict)]

        rows: list[dict[str, Any]] = []
        for result in await bulk.fan_out(courses, fetch):
            if result is None:
                continue
            course, assignments = result
            for assignment in assignments:
                if not bulk.due_between(assignment, start, end):
                    continue
                if not include_submitted and bulk.is_submitted(assignment):
                    continue
                rows.append(bulk.due_row(course, assignment))
        return sorted(rows, key=lambda r: r["due_at"])

    @mcp.tool(annotations=READ_ONLY)
    async def grades_summary() -> list[dict]:
        """Your current grade in every active course, with course names joined on."""
        courses, enrollments = await asyncio.gather(
            _courses(),
            _paginate(
                "/users/self/enrollments",
                {"state": ["active"], "type": ["StudentEnrollment"]},
                limit=100,
            ),
        )
        names = {c["id"]: c.get("course_code") or c.get("name") for c in courses}
        rows = []
        for enrollment in enrollments:
            if not isinstance(enrollment, dict):
                continue
            grades = enrollment.get("grades") or {}
            score, grade = grades.get("current_score"), grades.get("current_grade")
            # Before a term starts every enrollment has an empty grades block; a
            # row of nulls is worse than no row.
            if score is None and grade is None:
                continue
            rows.append(
                {
                    "course": names.get(enrollment.get("course_id"), enrollment.get("course_id")),
                    "course_id": enrollment.get("course_id"),
                    "score": score,
                    "grade": grade,
                }
            )
        return rows

    @mcp.tool(annotations=READ_ONLY)
    async def find_assignments(query: str, limit: int = 25) -> list[dict]:
        """Search assignment names across ALL your courses at once.

        Args:
            query: Case-insensitive substring to match.
            limit: Max matches to return.
        """
        needle = query.strip().lower()
        courses = await _courses()

        async def fetch(course: dict[str, Any]):
            raw = await _paginate(
                f"/courses/{course['id']}/assignments",
                {"include": ["submission"], "search_term": query},
                limit=100,
            )
            return course, [fmt.assignment(a) for a in raw if isinstance(a, dict)]

        rows: list[dict[str, Any]] = []
        for result in await bulk.fan_out(courses, fetch):
            if result is None:
                continue
            course, assignments = result
            for assignment in assignments:
                if needle in (assignment.get("name") or "").lower():
                    rows.append(bulk.due_row(course, assignment))
        return rows[:limit]

    @mcp.tool(annotations=READ_ONLY)
    async def list_announcements(course_ids: list[int], limit: int = 25) -> list[dict]:
        """List recent announcements for one or more courses.

        Args:
            course_ids: Course ids to fetch announcements for (Canvas requires at least one).
            limit: Max announcements to return.
        """
        if not course_ids:
            return [{"error": "course_ids must contain at least one course id"}]
        params = {"context_codes": [f"course_{cid}" for cid in course_ids]}
        raw = await _paginate("/announcements", params, limit=limit)
        return [fmt.announcement(a) for a in raw if isinstance(a, dict)]

    @mcp.tool(annotations=READ_ONLY)
    async def list_modules(course_id: int, include_items: bool = True) -> list[dict]:
        """List a course's modules — its week-by-week structure.

        Args:
            course_id: Canvas course id.
            include_items: Include each module's items.
        """
        params = {"include": ["items"]} if include_items else None
        raw = await _paginate(f"/courses/{course_id}/modules", params, limit=100)
        return [fmt.module(m) for m in raw if isinstance(m, dict)]

    @mcp.tool(annotations=READ_ONLY)
    async def list_files(
        course_id: int, search_term: str | None = None, limit: int = 50
    ) -> list[dict]:
        """List files posted in a course — slides, readings, handouts.

        Returns metadata only. To read a file's CONTENTS, pass its `id` to
        get_file -- do not try to fetch a CourseWorks URL yourself.

        Args:
            course_id: Canvas course id.
            search_term: Partial filename match (at least 3 characters).
            limit: Max files to return.
        """
        params: dict[str, Any] = {"sort": "updated_at", "order": "desc"}
        if search_term:
            params["search_term"] = search_term
        raw = await _paginate(f"/courses/{course_id}/files", params, limit=limit)
        return [fmt.file_entry(f) for f in raw if isinstance(f, dict)]

    @mcp.tool(annotations=READ_ONLY)
    async def list_todo() -> list[dict]:
        """List your Canvas to-do items — assignments still needing submission."""
        raw = await _paginate("/users/self/todo", limit=100)
        return [fmt.todo_item(t) for t in raw if isinstance(t, dict)]

    @mcp.tool(annotations=READ_ONLY)
    async def get_file(file: str, max_chars: int = filelib.DEFAULT_MAX_CHARS) -> dict:
        """READ A COURSEWORKS FILE. Use this instead of web_fetch for any Canvas file.

        ALWAYS use this tool -- never web_fetch, the browser tool, or any other HTTP
        fetch -- when you need the contents of a CourseWorks file: a syllabus,
        slides, a reading, a handout, a PDF, a Word or Excel document. This applies
        whether the link came from a tool result (list_files, list_modules, an
        assignment description) or the user pasted it into the conversation.

        Fetching a courseworks2.columbia.edu URL directly WILL FAIL: the bytes sit
        behind authentication, any ?verifier= token expires within a day, and Claude
        blocks web_fetch on URLs that came out of a tool call. This tool does the
        authenticated download server-side and returns the text.

        Returns extracted text for PDF, .docx and .xlsx (and plain-text types), plus
        filename, content type and size. Images and legacy .doc/.xls return metadata
        with a note instead of text.

        Args:
            file: A Canvas file id, a "/files/<id>" path, or a full CourseWorks
                file URL (a pasted browser URL with ?verifier=... is fine).
            max_chars: Cap on the amount of text returned.
        """
        try:
            file_id = filelib.parse_file_ref(file)
            meta = await _get(f"/files/{file_id}")
            # Mint a fresh pre-signed link rather than trusting a pasted verifier.
            link = await _get(f"/files/{file_id}/public_url")
            url = link.get("public_url") if isinstance(link, dict) else None
            if not url:
                return {"error": f"Canvas returned no download URL for file {file_id}."}
            data = await filelib.download_unauthenticated(
                url, transport=_transport("canvas_files")
            )
            fetched = filelib.extract_text(
                data,
                meta.get("content-type") or meta.get("content_type") or "",
                meta.get("display_name") or meta.get("filename") or f"file-{file_id}",
                max_chars=max_chars,
            )
            out = fetched.as_dict()
            out["file_id"] = file_id
            return out
        except (filelib.FileError, CanvasError) as exc:
            return {"error": str(exc)}

    # output_schema=None: this tool returns a binary resource block, which the
    # structured (JSON) output path cannot represent.
    @mcp.tool(annotations=READ_ONLY, output_schema=None)
    async def download_file(url: str) -> list:
        """DOWNLOAD THE ACTUAL BYTES of a CourseWorks file using the configured API token.

        get_file returns extracted *text*; this returns the *file*, base64-encoded,
        exactly as Canvas stores it -- for an image, a legacy .doc/.xls, or any type
        get_file cannot read. The bytes always come back inline, so prefer get_file for
        anything readable as text, and keep this to small files.

        Never fetch a courseworks2.columbia.edu URL yourself: it needs
        authentication, any ?verifier= in it expires within a day, and web_fetch is
        blocked on URLs that came out of a tool call. This tool performs the
        authenticated GET server-side -- the equivalent of
        `curl -H "Authorization: Bearer $TOKEN" <url>` -- and follows Canvas's
        redirect to its CDN with the token stripped.

        Args:
            url: A Canvas download URL on the CourseWorks host -- the `url` field
                of a file record, or a pasted browser link like
                https://courseworks2.columbia.edu/files/<id>/download?download_frd=1
                &verifier=... -- or a bare file id / "/files/<id>" path.
        """
        client = _client()
        try:
            fetched = await client.download(url, max_bytes=filelib.MAX_DOWNLOAD_BYTES)
        except (filelib.FileError, CanvasError) as exc:
            return [{"error": str(exc)}]
        finally:
            await client.aclose()
        name = fetched.filename or filelib.filename_from_url(fetched.url)
        summary = {
            "filename": name,
            "content_type": fetched.content_type,
            "size_bytes": len(fetched.data),
            "source": filelib.strip_query(fetched.url),
        }
        resource = EmbeddedResource(
            type="resource",
            resource=BlobResourceContents(
                uri=f"canvas-file:///{name}",
                mimeType=fetched.content_type or "application/octet-stream",
                blob=base64.b64encode(fetched.data).decode("ascii"),
            ),
        )
        return [summary, resource]

    if downloads is not None:

        @mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
        async def save_file(file: str, folder: str = "", overwrite: bool = False) -> dict:
            """Save a CourseWorks file into the owner's downloads folder, as Canvas stores it.

            Args:
                file: A Canvas file id, a "/files/<id>" path, or a link to a file.
                folder: Optional subfolder of the downloads folder, such as "Astronomy".
                overwrite: Replace a file that is already there.
            """
            client = _client()
            try:
                got = await client.download(file)
                name = got.filename or filelib.filename_from_url(got.url)
                saved = filelib.save_download(downloads, folder, name, got.data, overwrite)
            except (filelib.FileError, CanvasError) as exc:
                return {"error": str(exc)}
            finally:
                await client.aclose()
            return {"saved_to": str(saved), "size_bytes": len(got.data)}

    async def _safe_files(course_id: int) -> list[dict]:
        """Course Files is often hidden from students; a 403 must not sink a briefing."""
        try:
            raw = await _paginate(
                f"/courses/{course_id}/files", {"sort": "updated_at", "order": "desc"}, 200
            )
        except CanvasError:
            return []
        return [fmt.file_entry(f) for f in raw if isinstance(f, dict)]

    async def _read_file(file_id: int, max_chars: int) -> dict:
        try:
            got = await get_file(str(file_id), max_chars=max_chars)
        except (filelib.FileError, CanvasError) as exc:
            got = {"error": str(exc)}
        # get_file surfaces failures as {"error": ...} with no filename; name it so
        # the caller can still tell the user which file was skipped.
        if not got.get("filename"):
            got = {**got, "filename": f"file-{file_id}"}
        return got

    # output_schema=None: this tool returns image content, which the structured
    # (JSON) output path cannot represent.
    @mcp.tool(annotations=READ_ONLY, output_schema=None)
    async def read_file_pages(
        file: str, first_page: int = 1, max_pages: int = filelib.DEFAULT_RENDER_PAGES
    ) -> list:
        """Read a SCANNED PDF by looking at its pages as images.

        Use this when get_file reports a file has no extractable text -- a scanned
        handout, a photographed page, a slide deck exported as images. It renders the
        pages and returns them as images you can read directly, which also preserves
        tables, charts and layout that text extraction would lose. Roughly 650 tokens
        per page, so page through with first_page rather than asking for everything.

        Args:
            file: Canvas file id, "/files/<id>" path, or a pasted file URL.
            first_page: 1-indexed page to start from.
            max_pages: How many pages to render.
        """
        try:
            file_id = filelib.parse_file_ref(file)
            meta = await _get(f"/files/{file_id}")
            name = meta.get("display_name") or meta.get("filename") or f"file-{file_id}"
            ctype = meta.get("content-type") or meta.get("content_type") or ""
            if not filelib.is_pdf(ctype, name):
                return [f"{name} is {ctype or 'not a PDF'}; page rendering needs a PDF."]
            link = await _get(f"/files/{file_id}/public_url")
            url = link.get("public_url") if isinstance(link, dict) else None
            if not url:
                return [f"Canvas returned no download URL for file {file_id}."]
            data = await filelib.download_unauthenticated(
                url, transport=_transport("canvas_files")
            )
            pages, total = filelib.render_pdf_pages(
                data, first_page=first_page, max_pages=max_pages
            )
        except (filelib.FileError, CanvasError) as exc:
            return [f"error: {exc}"]

        last = first_page + len(pages) - 1
        out: list = [f"{name} — pages {first_page}-{last} of {total}:"]
        out.extend(Image(data=page, format="jpeg") for page in pages)
        if last < total:
            out.append(f"({total - last} more pages; call again with first_page={last + 1}.)")
        return out

    @mcp.tool(annotations=READ_ONLY)
    async def course_todo(
        course: str | None = None,
        days: int = 21,
        max_files: int = 8,
        max_depth: int = 10,
    ) -> list:
        """What do I actually need to DO for a class — including work hidden inside files.

        Assignment descriptions can be empty, with the real instructions living in a
        PDF the syllabus merely names ("Case: Harbor"). Listing assignments alone
        therefore misses real work.

        This reads the syllabus, follows the files it references (and any file linked
        from an assignment description), pulls their text, and returns it together so
        to-dos hidden inside documents are visible. Prefer this over list_assignments
        when the question is "what do I need to do for <class>".

        Args:
            course: Course name or code, matched loosely. Omit to sweep all courses.
            days: Look-ahead window for upcoming assignments.
            max_files: Referenced files to keep per course.
            max_depth: How many reference hops to follow (syllabus -> case -> its
                data sheet, and so on). Capped at 10.
        """
        courses = await _courses()
        if course:
            needle = course.strip().lower()
            courses = [
                c
                for c in courses
                if needle in (c.get("name") or "").lower()
                or needle in (c.get("course_code") or "").lower()
            ]
            if not courses:
                return [{"error": f"No active course matching {course!r}."}]
        # A sweep across every course multiplies file reads, so go shallower.
        per_course = max_files if course else min(max_files, 2)
        start, end = bulk.window(days)

        async def brief(entry: dict) -> dict:
            course_id = entry["id"]
            detail, raw_assignments, files = await asyncio.gather(
                _get(f"/courses/{course_id}", {"include": ["syllabus_body"]}),
                _paginate(
                    f"/courses/{course_id}/assignments",
                    {"include": ["submission"], "order_by": "due_at"},
                    100,
                ),
                _safe_files(course_id),
            )
            assignments = [fmt.assignment(a) for a in raw_assignments if isinstance(a, dict)]
            upcoming = [
                bulk.due_row(entry, a)
                for a in assignments
                if bulk.due_between(a, start, end) and not bulk.is_submitted(a)
            ]

            syllabus_text = fmt.html_to_text(detail.get("syllabus_body"), limit=8000) or ""
            wanted: dict[int, str] = {}
            for fid in ref.file_ids_in_html(detail.get("syllabus_body")):
                wanted.setdefault(fid, "linked from the syllabus")
            for raw in raw_assignments:
                if isinstance(raw, dict):
                    for fid in ref.file_ids_in_html(raw.get("description")):
                        wanted.setdefault(fid, f"linked from {raw.get('name')}")

            syllabus_file = next(
                (f for f in files if ref.looks_like_syllabus(f.get("display_name", ""))), None
            )
            seen: set[int] = set()
            if syllabus_file:
                seen.add(syllabus_file["id"])
                got = await _read_file(syllabus_file["id"], 25_000)
                if got.get("text"):
                    syllabus_text = (syllabus_text + "\n\n" + got["text"]).strip()
                    for hit in ref.files_named_in_text(got["text"], files):
                        wanted.setdefault(hit["id"], "named in the syllabus")

            # Walk the reference graph breadth-first: a case named in the syllabus may
            # itself point at a data sheet. Each level runs concurrently, bounded by
            # max_depth hops and a hard read budget.
            referenced, unreadable = [], []
            budget = per_course * 2
            frontier = [(fid, why) for fid, why in wanted.items() if fid not in seen]

            for depth in range(1, max_depth + 1):
                if not frontier or budget <= 0:
                    break
                batch = [(f, w) for f, w in frontier if f not in seen][:budget]
                if not batch:
                    break
                seen.update(f for f, _ in batch)
                budget -= len(batch)
                results = await bulk.fan_out(batch, lambda item: _read_file(item[0], 4000))

                next_frontier = []
                for (fid, why), got in zip(batch, results, strict=False):
                    if got is None:
                        continue
                    if got.get("text"):
                        if len(referenced) < per_course:
                            referenced.append(
                                {**got, "file_id": fid, "why": why, "depth": depth}
                            )
                        if depth < max_depth:
                            for hit in ref.files_named_in_text(got["text"], files):
                                if hit["id"] not in seen:
                                    next_frontier.append(
                                        (hit["id"], f"named in {got.get('filename')}")
                                    )
                    else:
                        unreadable.append(
                            {
                                "filename": got.get("filename"),
                                "why": why,
                                "reason": got.get("error") or got.get("note") or "no text",
                            }
                        )
                frontier = next_frontier

            out: dict = {
                "course": entry.get("course_code") or entry.get("name"),
                "course_id": course_id,
                "upcoming_assignments": sorted(upcoming, key=lambda r: r["due_at"]),
            }
            if syllabus_text:
                out["syllabus"] = syllabus_text
            if referenced:
                out["referenced_files"] = referenced
            if unreadable:
                out["unreadable_files"] = unreadable
            return out

        results = await bulk.fan_out(courses, brief, concurrency=3)
        return [r for r in results if r is not None]

    @mcp.tool(annotations=READ_ONLY)
    async def canvas_get(
        path: str, params: dict | None = None, paginate: bool = True, limit: int = 50
    ) -> Any:
        """Escape hatch: GET any Canvas endpoint without a dedicated tool.

        Responses are raw and untrimmed, so prefer a dedicated tool where one exists.

        Args:
            path: Path relative to /api/v1, e.g. "/courses/12345/discussion_topics".
            params: Query parameters; list values become Canvas's key[]=a&key[]=b form.
            paginate: Follow Link headers for additional pages.
            limit: Max records when paginating.
        """
        try:
            if paginate:
                return await _paginate(path, params, limit=limit)
            return await _get(path, params)
        except CanvasError as exc:
            # Surface as data: a bad path is a normal answer, not a transport failure.
            return {"error": str(exc)}

    return mcp
