"""Cross-course aggregation.

Answering "what's due soon?" one course at a time means N round trips whose
intermediate results — every assignment in every course — pass through the model's
context so it can discard most of them. These helpers fan out concurrently and
return only the rows that match, so the cost scales with the answer rather than
with the size of the courseload.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

T = TypeVar("T")
R = TypeVar("R")

# Canvas throttles aggressively; a handful of concurrent requests is the sweet spot
# between latency and tripping the 403 rate limiter.
DEFAULT_CONCURRENCY = 5


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_timestamp(value: str | None) -> datetime | None:
    """Parse a Canvas ISO-8601 timestamp, tolerating the trailing 'Z'."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def fan_out(
    items: list[T],
    fn: Callable[[T], Awaitable[R]],
    *,
    concurrency: int = DEFAULT_CONCURRENCY,
) -> list[R | None]:
    """Run ``fn`` over every item concurrently, capped at ``concurrency`` in flight.

    A failure on one item yields ``None`` in its slot rather than aborting the whole
    fan-out — one inaccessible course should not sink a cross-course query.
    """
    semaphore = asyncio.Semaphore(concurrency)

    async def run(item: T) -> R | None:
        async with semaphore:
            try:
                return await fn(item)
            except Exception:
                return None

    return await asyncio.gather(*(run(i) for i in items))


def due_between(
    assignment: dict[str, Any],
    start: datetime,
    end: datetime,
) -> bool:
    due = parse_timestamp(assignment.get("due_at"))
    return due is not None and start <= due <= end


def is_submitted(assignment: dict[str, Any]) -> bool:
    submission = assignment.get("my_submission") or {}
    return bool(submission.get("submitted_at")) or submission.get("workflow_state") == "graded"


def due_row(course: dict[str, Any], assignment: dict[str, Any]) -> dict[str, Any]:
    """Flatten a course/assignment pair into one line of an answer."""
    submission = assignment.get("my_submission") or {}
    row = {
        "course": course.get("course_code") or course.get("name"),
        "course_id": course.get("id"),
        "assignment": assignment.get("name"),
        "assignment_id": assignment.get("id"),
        "due_at": assignment.get("due_at"),
        "points_possible": assignment.get("points_possible"),
        "submitted": is_submitted(assignment),
        "html_url": assignment.get("html_url"),
    }
    if submission.get("score") is not None:
        row["score"] = submission["score"]
    return {k: v for k, v in row.items() if v is not None}


def window(days: int, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    """The [now, now+days] window a 'due soon' question implies."""
    start = now or utcnow()
    return start, start + timedelta(days=days)
