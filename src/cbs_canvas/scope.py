"""Which courses this installation leaves alone.

Canvas enrolls people in sites that are not their courses: placement exams, career
shells, orientation pages. Their assignments turn up in every list that spans all
enrollments. A scope names words; a course whose name or code contains one of them is
excluded, and the client then refuses to read it and drops its rows from other lists.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

ENV = "CANVAS_EXCLUDE_COURSES"
# How long a list of excluded course ids is trusted before Canvas is asked again.
DEFAULT_TTL = 600.0
_NAME_FIELDS = ("name", "course_code", "original_name")


class CourseScope:
    """Words that exclude a course, and the ids of the courses they currently match.

    Share one instance between clients of the same Canvas site: the ids are looked up
    once and kept for ``ttl`` seconds.
    """

    def __init__(self, exclude: Iterable[str] = (), *, ttl: float = DEFAULT_TTL) -> None:
        self.exclude: tuple[str, ...] = tuple(
            dict.fromkeys(w.strip().lower() for w in exclude if w and w.strip())
        )
        self._ttl = ttl
        self._ids: frozenset[int] | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> CourseScope:
        """Read a comma-separated list of words from ``CANVAS_EXCLUDE_COURSES``."""
        return cls(parse_words((os.environ if env is None else env).get(ENV, "")))

    def __bool__(self) -> bool:
        return bool(self.exclude)

    def __repr__(self) -> str:
        return f"CourseScope(exclude={list(self.exclude)!r})"

    def excludes(self, course: Mapping[str, Any]) -> bool:
        """Does this course's name or code contain an excluded word?"""
        text = " \n ".join(str(course.get(f) or "") for f in _NAME_FIELDS).lower()
        return any(word in text for word in self.exclude)

    async def excluded_ids(
        self, fetch_courses: Callable[[], Awaitable[list[Any]]]
    ) -> frozenset[int]:
        """Ids of the excluded courses, asking Canvas for the course list when stale.

        A failed lookup raises: reading on without knowing what to leave out would
        quietly undo the exclusion.
        """
        if not self.exclude:
            return frozenset()
        async with self._lock:
            fresh = self._ids is not None and time.monotonic() - self._fetched_at < self._ttl
            if not fresh:
                courses = await fetch_courses()
                self._ids = frozenset(
                    c["id"]
                    for c in courses
                    if isinstance(c, dict) and isinstance(c.get("id"), int) and self.excludes(c)
                )
                self._fetched_at = time.monotonic()
            return self._ids or frozenset()


def parse_words(raw: str | None) -> list[str]:
    return [w.strip() for w in (raw or "").split(",") if w.strip()]
