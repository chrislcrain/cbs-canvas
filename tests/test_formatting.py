from __future__ import annotations

from cbs_canvas import formatting as fmt


def test_html_to_text_strips_tags_and_decodes_entities():
    assert fmt.html_to_text("<p>Read <b>ch. 3</b> &amp; ch. 4</p>") == "Read ch. 3 & ch. 4"


def test_html_to_text_turns_block_tags_into_line_breaks():
    assert fmt.html_to_text("<li>one</li><li>two</li>") == "one\ntwo"


def test_html_to_text_truncates_and_says_so():
    out = fmt.html_to_text("<p>" + "x" * 5000 + "</p>", limit=100)
    assert out.endswith("chars total]")
    assert "truncated" in out
    assert len(out) < 200


def test_html_to_text_returns_none_for_empty_and_tag_only_input():
    assert fmt.html_to_text(None) is None
    assert fmt.html_to_text("") is None
    assert fmt.html_to_text("<p></p>") is None


def test_course_drops_noise_and_lifts_the_student_grade():
    raw = {
        "id": 1,
        "name": "Intro Astronomy",
        "course_code": "ASTR101",
        "workflow_state": "available",
        "term": {"id": 9, "name": "Fall 2030", "start_at": "..."},
        "teachers": [{"display_name": "Prof. Rivera"}],
        "enrollments": [
            {"type": "ta", "computed_current_score": 100},
            {"type": "student", "computed_current_score": 80.5, "computed_current_grade": "B-"},
        ],
        "calendar": {"ics": "..."},
        "apply_assignment_group_weights": False,
        "blueprint": False,
    }
    out = fmt.course(raw)
    assert out["term"] == "Fall 2030"
    assert out["teachers"] == ["Prof. Rivera"]
    assert out["current_grade"] == {"computed_current_score": 80.5, "computed_current_grade": "B-"}
    assert "calendar" not in out and "blueprint" not in out


def test_course_without_enrollments_has_no_grade_key():
    assert "current_grade" not in fmt.course({"id": 1, "name": "X"})


def test_assignment_folds_in_the_callers_own_submission():
    out = fmt.assignment(
        {
            "id": 7,
            "name": "Problem Set 2",
            "due_at": "2026-09-01T03:59:00Z",
            "points_possible": 20,
            "description": "<p>Do the <i>odd</i> problems.</p>",
            "submission": {"attempt": 1, "score": 10, "workflow_state": "graded", "late": False},
            "lti_context_id": "noise",
        }
    )
    assert out["description"] == "Do the odd problems."
    assert out["my_submission"]["score"] == 10
    assert "lti_context_id" not in out


def test_submission_flattens_comments():
    out = fmt.submission(
        {
            "id": 3,
            "score": 10,
            "submission_comments": [
                {"author_name": "Prof. Rivera", "comment": "<p>Nice work</p>", "created_at": "t"}
            ],
        }
    )
    assert out["comments"] == [
        {"author": "Prof. Rivera", "created_at": "t", "comment": "Nice work"}
    ]


def test_planner_item_lifts_title_and_due_date_out_of_plannable():
    out = fmt.planner_item(
        {
            "plannable_id": 5,
            "plannable_type": "assignment",
            "context_name": "Intro Astronomy",
            "plannable": {"title": "Case Memo", "due_at": "2026-09-10T03:59:00Z"},
            "submissions": {"submitted": False, "graded": False},
        }
    )
    assert out["title"] == "Case Memo"
    assert out["due_at"] == "2026-09-10T03:59:00Z"
    assert out["status"] == {}  # all-false flags are dropped as uninformative


def test_planner_item_handles_submissions_false_for_notes():
    out = fmt.planner_item(
        {
            "plannable_id": 1,
            "plannable_type": "planner_note",
            "plannable": {"title": "Read"},
            "submissions": False,
        }
    )
    assert out["title"] == "Read"
    assert "status" not in out


def test_enrollment_grade_projects_only_the_grade_block():
    out = fmt.enrollment_grade(
        {
            "id": 2,
            "course_id": 1,
            "type": "StudentEnrollment",
            "grades": {"current_score": 80.5, "current_grade": "B-", "html_url": "noise"},
            "user": {"id": 99, "name": "noise"},
        }
    )
    assert out["grades"] == {"current_score": 80.5, "current_grade": "B-"}
    assert "user" not in out


def test_file_entry_omits_the_download_url():
    """Surfacing Canvas's pre-signed url invites a web_fetch that always fails;
    callers should use the id with get_file instead."""
    out = fmt.file_entry(
        {
            "id": 12345678,
            "display_name": "syllabus.pdf",
            "size": 250000,
            "url": "https://courseworks2.columbia.edu/files/12345678/download?verifier=abc",
        }
    )
    assert out["id"] == 12345678
    assert "url" not in out
