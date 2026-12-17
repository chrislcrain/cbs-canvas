from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from cbs_canvas import bulk

NOW = datetime(2026, 8, 21, tzinfo=UTC)


def test_parse_timestamp_accepts_canvas_z_suffix():
    assert bulk.parse_timestamp("2026-09-01T21:00:00Z") == datetime(2026, 9, 1, 21, tzinfo=UTC)


def test_parse_timestamp_assumes_utc_when_offset_is_absent():
    assert bulk.parse_timestamp("2026-09-01T21:00:00").tzinfo == UTC


def test_parse_timestamp_returns_none_for_missing_or_malformed_input():
    assert bulk.parse_timestamp(None) is None
    assert bulk.parse_timestamp("") is None
    assert bulk.parse_timestamp("not a date") is None


def test_window_spans_now_to_now_plus_days():
    start, end = bulk.window(14, now=NOW)
    assert start == NOW
    assert end == NOW + timedelta(days=14)


def test_due_between_excludes_undated_and_out_of_range_work():
    start, end = bulk.window(14, now=NOW)
    assert bulk.due_between({"due_at": "2026-08-25T00:00:00Z"}, start, end)
    assert not bulk.due_between({"due_at": "2026-10-01T00:00:00Z"}, start, end)
    assert not bulk.due_between({"due_at": "2026-08-01T00:00:00Z"}, start, end)
    assert not bulk.due_between({}, start, end)


def test_due_between_includes_the_window_boundaries():
    start, end = bulk.window(14, now=NOW)
    assert bulk.due_between({"due_at": "2026-08-21T00:00:00Z"}, start, end)
    assert bulk.due_between({"due_at": "2026-09-04T00:00:00Z"}, start, end)


def test_is_submitted_counts_both_submitted_and_graded():
    assert bulk.is_submitted({"my_submission": {"submitted_at": "2026-08-01T00:00:00Z"}})
    assert bulk.is_submitted({"my_submission": {"workflow_state": "graded"}})
    assert not bulk.is_submitted({"my_submission": {"workflow_state": "unsubmitted"}})
    assert not bulk.is_submitted({})


def test_due_row_flattens_course_and_assignment_and_drops_empties():
    row = bulk.due_row(
        {"id": 1, "course_code": "ASTR101"},
        {
            "id": 7,
            "name": "Problem Set 1",
            "due_at": "2026-09-18T03:59:00Z",
            "points_possible": 20,
            "my_submission": {"score": 10, "submitted_at": "2026-09-17T00:00:00Z"},
        },
    )
    assert row["course"] == "ASTR101"
    assert row["assignment"] == "Problem Set 1"
    assert row["submitted"] is True
    assert row["score"] == 10
    assert "html_url" not in row  # absent upstream, so absent here


def test_due_row_falls_back_to_course_name_without_a_code():
    row = bulk.due_row({"id": 1, "name": "Intro Astronomy"}, {"id": 2, "name": "PS1"})
    assert row["course"] == "Intro Astronomy"


async def test_fan_out_preserves_input_order():
    async def double(n: int) -> int:
        await asyncio.sleep(0.01 if n % 2 else 0)  # finish out of order
        return n * 2

    assert await bulk.fan_out([1, 2, 3, 4], double) == [2, 4, 6, 8]


async def test_fan_out_isolates_a_failing_item_as_none():
    """One inaccessible course must not sink the whole cross-course query."""

    async def flaky(n: int) -> int:
        if n == 2:
            raise RuntimeError("403 from Canvas")
        return n

    assert await bulk.fan_out([1, 2, 3], flaky) == [1, None, 3]


async def test_fan_out_respects_the_concurrency_cap():
    in_flight = 0
    peak = 0

    async def track(_n: int) -> None:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1

    await bulk.fan_out(list(range(12)), track, concurrency=3)
    assert peak <= 3
