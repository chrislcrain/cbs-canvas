"""What the tools do, as plain functions.

``Canvas`` holds the reads the MCP tools expose. The tools in ``server`` are thin
wrappers over it, so a program that imports this package gets the same answers, the
same trimming and the same course scope as a model that calls the tools. Nothing here
knows about MCP.

Methods raise ``CanvasError`` (or ``files.FileError``) on failure; a tool decides how
to show that to a model.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from . import bulk
from . import files as filelib
from . import formatting as fmt
from . import references as ref
from .client import CanvasClient, CanvasConfig, CanvasError, DownloadedFile
from .scope import CourseScope

BUCKETS = ("upcoming", "unsubmitted", "past", "overdue", "undated", "future")


class BadArgument(CanvasError):
    """The caller asked for something that cannot be looked up as given."""


class NotRenderable(filelib.FileError):
    """The file exists but has no pages to render (not a PDF, or no download link)."""


@dataclass(frozen=True)
class RenderedPages:
    """Some pages of a PDF as JPEG bytes, and how many pages the file has."""

    filename: str
    first_page: int
    pages: list[bytes]
    total: int


class Canvas:
    """Read-only access to one person's Canvas account.

    ``scope`` leaves courses out everywhere (see ``scope.CourseScope``). ``transport``
    is called with "canvas" or "canvas_files" for each HTTP client, for metrics or
    tests.
    """

    def __init__(
        self,
        config: CanvasConfig,
        *,
        scope: CourseScope | None = None,
        transport: Callable[[str], httpx.AsyncBaseTransport] | None = None,
    ) -> None:
        self.config = config
        self.scope = scope
        self._transport_for = transport

    # ------------------------------------------------------------------ plumbing
    def _transport(self, upstream: str) -> httpx.AsyncBaseTransport | None:
        return self._transport_for(upstream) if self._transport_for else None

    def client(self) -> CanvasClient:
        """A new client. One per call: a pooled one held open while idle is a leak."""
        return CanvasClient(self.config, transport=self._transport("canvas"), scope=self.scope)

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        client = self.client()
        try:
            return await client.get(path, params)
        finally:
            await client.aclose()

    async def _paginate(
        self, path: str, params: dict[str, Any] | None = None, limit: int | None = None
    ) -> list[Any]:
        client = self.client()
        try:
            return await client.paginate(path, params, limit=limit)
        finally:
            await client.aclose()

    async def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        paginate: bool = True,
        limit: int | None = 50,
    ) -> Any:
        """GET any Canvas endpoint, raw and untrimmed."""
        if paginate:
            return await self._paginate(path, params, limit=limit)
        return await self._get(path, params)

    # ------------------------------------------------------------------- courses
    async def courses(self, include_grades: bool = False) -> list[dict[str, Any]]:
        include = ["term", "teachers"] + (["total_scores"] if include_grades else [])
        raw = await self._paginate(
            "/courses",
            {
                "include": include,
                "enrollment_type": "student",
                "enrollment_state": "active",
            },
            limit=100,
        )
        return [fmt.course(c) for c in raw if isinstance(c, dict)]

    async def course(self, course_id: int) -> dict[str, Any]:
        raw = await self._get(
            f"/courses/{course_id}", {"include": ["term", "teachers", "syllabus_body"]}
        )
        out = fmt.course(raw)
        if syllabus := fmt.html_to_text(raw.get("syllabus_body"), limit=6000):
            out["syllabus"] = syllabus
        return out

    async def grades_summary(self) -> list[dict[str, Any]]:
        courses, enrollments = await asyncio.gather(
            self.courses(),
            self._paginate(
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

    # --------------------------------------------------------------- assignments
    async def assignments(
        self, course_id: int, bucket: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"include": ["submission"], "order_by": "due_at"}
        if bucket:
            if bucket not in BUCKETS:
                raise BadArgument(f"bucket must be one of {sorted(BUCKETS)}, got {bucket!r}")
            params["bucket"] = bucket
        raw = await self._paginate(f"/courses/{course_id}/assignments", params, limit=limit)
        return [fmt.assignment(a) for a in raw if isinstance(a, dict)]

    async def assignment(self, course_id: int, assignment_id: int) -> dict[str, Any]:
        raw = await self._get(
            f"/courses/{course_id}/assignments/{assignment_id}", {"include": ["submission"]}
        )
        return fmt.assignment(raw)

    async def my_submission(self, course_id: int, assignment_id: int) -> dict[str, Any]:
        raw = await self._get(
            f"/courses/{course_id}/assignments/{assignment_id}/submissions/self",
            {"include": ["submission_comments", "rubric_assessment", "assignment"]},
        )
        out = fmt.submission(raw)
        if assignment := raw.get("assignment"):
            out["assignment_name"] = assignment.get("name")
            out["points_possible"] = assignment.get("points_possible")
        return out

    async def due_soon(self, days: int = 14, include_submitted: bool = False) -> list[dict]:
        start, end = bulk.window(days)
        courses = await self.courses()

        async def fetch(course: dict[str, Any]):
            raw = await self._paginate(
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

    async def find_assignments(self, query: str, limit: int = 25) -> list[dict[str, Any]]:
        needle = query.strip().lower()
        courses = await self.courses()

        async def fetch(course: dict[str, Any]):
            raw = await self._paginate(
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

    async def todo(self) -> list[dict[str, Any]]:
        raw = await self._paginate("/users/self/todo", limit=100)
        return [fmt.todo_item(t) for t in raw if isinstance(t, dict)]

    # ----------------------------------------------------------- course contents
    async def announcements(self, course_ids: list[int], limit: int = 25) -> list[dict]:
        if not course_ids:
            raise BadArgument("course_ids must contain at least one course id")
        params = {"context_codes": [f"course_{cid}" for cid in course_ids]}
        raw = await self._paginate("/announcements", params, limit=limit)
        return [fmt.announcement(a) for a in raw if isinstance(a, dict)]

    async def modules(self, course_id: int, include_items: bool = True) -> list[dict]:
        params = {"include": ["items"]} if include_items else None
        raw = await self._paginate(f"/courses/{course_id}/modules", params, limit=100)
        return [fmt.module(m) for m in raw if isinstance(m, dict)]

    async def files(
        self, course_id: int, search_term: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"sort": "updated_at", "order": "desc"}
        if search_term:
            params["search_term"] = search_term
        raw = await self._paginate(f"/courses/{course_id}/files", params, limit=limit)
        return [fmt.file_entry(f) for f in raw if isinstance(f, dict)]

    async def _safe_files(self, course_id: int) -> list[dict]:
        """Course Files is often hidden from students; a 403 must not sink a briefing."""
        try:
            raw = await self._paginate(
                f"/courses/{course_id}/files", {"sort": "updated_at", "order": "desc"}, 200
            )
        except CanvasError:
            return []
        return [fmt.file_entry(f) for f in raw if isinstance(f, dict)]

    # --------------------------------------------------------------------- files
    async def _presigned(self, file_id: int) -> tuple[dict[str, Any], str | None]:
        """A file's metadata and a freshly minted pre-signed link to its bytes."""
        meta = await self._get(f"/files/{file_id}")
        # Mint a fresh pre-signed link rather than trusting a pasted verifier.
        link = await self._get(f"/files/{file_id}/public_url")
        return meta, link.get("public_url") if isinstance(link, dict) else None

    async def read_file(
        self, file: str, max_chars: int = filelib.DEFAULT_MAX_CHARS
    ) -> dict[str, Any]:
        """A file's extracted text plus its name, type and size."""
        file_id = filelib.parse_file_ref(file)
        meta, url = await self._presigned(file_id)
        if not url:
            raise filelib.FileError(f"Canvas returned no download URL for file {file_id}.")
        data = await filelib.download_unauthenticated(
            url, transport=self._transport("canvas_files")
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

    async def _read_file_or_error(self, file_id: int, max_chars: int) -> dict[str, Any]:
        try:
            got = await self.read_file(str(file_id), max_chars=max_chars)
        except (filelib.FileError, CanvasError) as exc:
            got = {"error": str(exc)}
        # A failure carries no filename; name it so the caller can still tell the
        # user which file was skipped.
        if not got.get("filename"):
            got = {**got, "filename": f"file-{file_id}"}
        return got

    async def download(
        self, ref: str, *, max_bytes: int = filelib.MAX_DOWNLOAD_BYTES
    ) -> DownloadedFile:
        """A file's bytes as Canvas stores them, fetched with the token."""
        client = self.client()
        try:
            return await client.download(ref, max_bytes=max_bytes)
        finally:
            await client.aclose()

    async def file_pages(
        self, file: str, first_page: int = 1, max_pages: int = filelib.DEFAULT_RENDER_PAGES
    ) -> RenderedPages:
        """Render pages of a PDF as images, for scans with no text to extract."""
        file_id = filelib.parse_file_ref(file)
        meta = await self._get(f"/files/{file_id}")
        name = meta.get("display_name") or meta.get("filename") or f"file-{file_id}"
        ctype = meta.get("content-type") or meta.get("content_type") or ""
        if not filelib.is_pdf(ctype, name):
            raise NotRenderable(f"{name} is {ctype or 'not a PDF'}; page rendering needs a PDF.")
        link = await self._get(f"/files/{file_id}/public_url")
        url = link.get("public_url") if isinstance(link, dict) else None
        if not url:
            raise NotRenderable(f"Canvas returned no download URL for file {file_id}.")
        data = await filelib.download_unauthenticated(
            url, transport=self._transport("canvas_files")
        )
        pages, total = filelib.render_pdf_pages(data, first_page=first_page, max_pages=max_pages)
        return RenderedPages(filename=name, first_page=first_page, pages=pages, total=total)

    # --------------------------------------------------------------- course_todo
    async def course_todo(
        self,
        course: str | None = None,
        days: int = 21,
        max_files: int = 8,
        max_depth: int = 10,
    ) -> list[dict[str, Any]]:
        """What a class asks for, including work described only inside its files."""
        courses = await self.courses()
        if course:
            needle = course.strip().lower()
            courses = [
                c
                for c in courses
                if needle in (c.get("name") or "").lower()
                or needle in (c.get("course_code") or "").lower()
            ]
            if not courses:
                raise BadArgument(f"No active course matching {course!r}.")
        # A sweep across every course multiplies file reads, so go shallower.
        per_course = max_files if course else min(max_files, 2)
        start, end = bulk.window(days)

        async def brief(entry: dict) -> dict:
            course_id = entry["id"]
            detail, raw_assignments, files = await asyncio.gather(
                self._get(f"/courses/{course_id}", {"include": ["syllabus_body"]}),
                self._paginate(
                    f"/courses/{course_id}/assignments",
                    {"include": ["submission"], "order_by": "due_at"},
                    100,
                ),
                self._safe_files(course_id),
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
                got = await self._read_file_or_error(syllabus_file["id"], 25_000)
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
                results = await bulk.fan_out(
                    batch, lambda item: self._read_file_or_error(item[0], 4000)
                )

                next_frontier = []
                for (fid, why), got in zip(batch, results, strict=False):
                    if got is None:
                        continue
                    if got.get("text"):
                        if len(referenced) < per_course:
                            referenced.append({**got, "file_id": fid, "why": why, "depth": depth})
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
