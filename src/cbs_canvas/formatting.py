"""Shrink Canvas payloads to the fields a student actually asks about.

A raw Canvas course carries ~40 keys, an assignment ~50, most of them LTI plumbing
and permission flags. Passing those through verbatim burns context and buries the
answer, so every tool returns a projection built here.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v]+")
_BLANK_LINES = re.compile(r"\n{3,}")

HTML_SNIPPET_CHARS = 2000


def html_to_text(html: str | None, *, limit: int = HTML_SNIPPET_CHARS) -> str | None:
    """Flatten Canvas's rich-text HTML into plain text, truncating politely."""
    if not html:
        return None
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", html, flags=re.IGNORECASE)
    text = _TAG.sub("", text)
    text = unescape(text)
    text = _WS.sub(" ", text)
    text = _BLANK_LINES.sub("\n\n", text).strip()
    if not text:
        return None
    if len(text) > limit:
        text = text[:limit].rstrip() + f"… [truncated, {len(text)} chars total]"
    return text


def _pick(source: dict[str, Any], *keys: str) -> dict[str, Any]:
    """Copy keys that are present and not None, preserving the given order."""
    return {k: source[k] for k in keys if source.get(k) is not None}


def course(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "id", "name", "course_code", "workflow_state", "start_at", "end_at")
    if term := raw.get("term"):
        out["term"] = term.get("name")
    if teachers := raw.get("teachers"):
        out["teachers"] = [t.get("display_name") for t in teachers if t.get("display_name")]
    # Present only when the caller asked for include[]=total_scores.
    for enrollment in raw.get("enrollments") or []:
        if enrollment.get("type") == "student":
            grade = _pick(enrollment, "computed_current_score", "computed_current_grade")
            if grade:
                out["current_grade"] = grade
            break
    return out


def assignment(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(
        raw,
        "id",
        "name",
        "course_id",
        "due_at",
        "unlock_at",
        "lock_at",
        "points_possible",
        "html_url",
        "published",
    )
    if types := raw.get("submission_types"):
        out["submission_types"] = types
    if raw.get("has_submitted_submissions") is not None:
        out["has_submitted_submissions"] = raw["has_submitted_submissions"]
    if description := html_to_text(raw.get("description")):
        out["description"] = description
    # include[]=submission folds the caller's own submission into the assignment.
    if sub := raw.get("submission"):
        out["my_submission"] = submission(sub)
    return out


def submission(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(
        raw,
        "id",
        "assignment_id",
        "attempt",
        "submitted_at",
        "workflow_state",
        "score",
        "grade",
        "graded_at",
        "late",
        "missing",
        "excused",
        "html_url",
    )
    if comments := raw.get("submission_comments"):
        out["comments"] = [
            {
                "author": c.get("author_name"),
                "created_at": c.get("created_at"),
                "comment": html_to_text(c.get("comment"), limit=500),
            }
            for c in comments
        ]
    if rubric := raw.get("rubric_assessment"):
        out["rubric_assessment"] = rubric
    return out


def announcement(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "id", "title", "posted_at", "html_url", "context_code")
    if author := raw.get("author"):
        out["author"] = author.get("display_name")
    if message := html_to_text(raw.get("message")):
        out["message"] = message
    return out


def calendar_event(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(
        raw,
        "id",
        "title",
        "type",
        "start_at",
        "end_at",
        "all_day",
        "location_name",
        "html_url",
        "context_name",
    )
    if desc := html_to_text(raw.get("description"), limit=500):
        out["description"] = desc
    if assignment_payload := raw.get("assignment"):
        out["assignment"] = _pick(assignment_payload, "id", "due_at", "points_possible")
    return out


def planner_item(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "plannable_id", "plannable_type", "plannable_date", "html_url", "context_name")
    plannable = raw.get("plannable") or {}
    out["title"] = plannable.get("title") or plannable.get("name")
    for key in ("due_at", "todo_date", "points_possible"):
        if plannable.get(key) is not None:
            out[key] = plannable[key]
    # `submissions` is False for non-assignment items, a dict otherwise.
    status = raw.get("submissions")
    if isinstance(status, dict):
        out["status"] = {k: v for k, v in status.items() if v}
    return {k: v for k, v in out.items() if v is not None}


def todo_item(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "type", "ignore", "html_url", "context_type", "course_id")
    if assignment_payload := raw.get("assignment"):
        out["assignment"] = _pick(
            assignment_payload, "id", "name", "due_at", "points_possible", "html_url"
        )
    if raw.get("needs_grading_count") is not None:
        out["needs_grading_count"] = raw["needs_grading_count"]
    return out


def module(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "id", "name", "position", "state", "unlock_at", "items_count")
    if items := raw.get("items"):
        out["items"] = [
            _pick(i, "id", "title", "type", "html_url", "content_id", "completion_requirement")
            for i in items
        ]
    return out


def file_entry(raw: dict[str, Any]) -> dict[str, Any]:
    """Project a Canvas file record.

    Deliberately omits Canvas's ``url``: it is a short-lived pre-signed download
    link, and surfacing it invites a client to fetch it directly -- which fails,
    because Claude blocks web_fetch on URLs that came out of a tool call. The
    ``id`` is what callers need; ``get_file`` turns it into content.
    """
    return _pick(
        raw,
        "id",
        "display_name",
        "filename",
        "content-type",
        "size",
        "created_at",
        "updated_at",
    )


def enrollment_grade(raw: dict[str, Any]) -> dict[str, Any]:
    out = _pick(raw, "id", "course_id", "type", "enrollment_state")
    if grades := raw.get("grades"):
        out["grades"] = _pick(
            grades,
            "current_score",
            "current_grade",
            "final_score",
            "final_grade",
            "unposted_current_score",
        )
    return out
