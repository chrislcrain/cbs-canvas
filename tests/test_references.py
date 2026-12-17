from __future__ import annotations

from cbs_canvas import references as ref


def test_file_ids_come_from_hrefs_before_html_is_flattened():
    """html_to_text strips tags, so ids must be pulled while the markup is intact."""
    html = '<p>See <a href="/courses/1/files/12345678/download?wrap=1">the case</a>.</p>'
    assert ref.file_ids_in_html(html) == [12345678]


def test_file_ids_dedupe_and_preserve_order():
    html = '<a href="/files/5">a</a><a href="/files/9">b</a><a href="/files/5">c</a>'
    assert ref.file_ids_in_html(html) == [5, 9]


def test_file_ids_handles_empty_input():
    assert ref.file_ids_in_html(None) == []
    assert ref.file_ids_in_html("<p>no links</p>") == []


def test_file_stem_drops_session_prefix_and_extension():
    assert ref.file_stem("01Harbor.pdf") == "harbor"
    assert ref.file_stem("23Mill.pdf") == "mill"
    assert ref.file_stem("SampleReleaseForm.pdf") == "samplereleaseform"


def test_files_named_in_text_finds_a_case_the_syllabus_mentions():
    """The syllabus says 'Case: Harbor'; the file is '01Harbor.pdf'."""
    files = [
        {"id": 1, "display_name": "01Harbor.pdf"},
        {"id": 2, "display_name": "03Lantern.pdf"},
        {"id": 3, "display_name": "02Syll101Fall2030.pdf"},
    ]
    text = "2. Week 2: Orbits. Read: Chapter 2. Case: Harbor. Prepare: ..."
    assert [f["id"] for f in ref.files_named_in_text(text, files)] == [1]


def test_files_named_in_text_matches_whole_words_only():
    """A stem must not fire on a longer word that merely contains it."""
    files = [{"id": 1, "display_name": "23Mill.pdf"}]
    assert ref.files_named_in_text("the mills were closed", files) == []
    assert [f["id"] for f in ref.files_named_in_text("Case: Mill", files)] == [1]


def test_files_named_in_text_skips_stems_too_short_to_be_distinctive():
    files = [{"id": 1, "display_name": "01AB.pdf"}]
    assert ref.files_named_in_text("ab ab ab", files) == []


def test_files_named_in_text_is_case_insensitive():
    files = [{"id": 1, "display_name": "19Wexford.pdf"}]
    assert len(ref.files_named_in_text("case: WEXFORD", files)) == 1


def test_files_named_in_text_handles_empty_text():
    assert ref.files_named_in_text("", [{"id": 1, "display_name": "01Harbor.pdf"}]) == []


def test_looks_like_syllabus():
    assert ref.looks_like_syllabus("02Syll101Fall2030.pdf")
    assert ref.looks_like_syllabus("Course Syllabus.docx")
    assert not ref.looks_like_syllabus("01Harbor.pdf")
