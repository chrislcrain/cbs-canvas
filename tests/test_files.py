from __future__ import annotations

import httpx
import pytest

from cbs_canvas import files as filelib
from cbs_canvas.files import FileError, extract_text, parse_file_ref


@pytest.mark.parametrize(
    "ref,expected",
    [
        (12345678, 12345678),
        ("12345678", 12345678),
        ("/files/12345678", 12345678),
        ("https://courseworks2.columbia.edu/files/12345678/download?download_frd=1", 12345678),
        (
            "https://courseworks2.columbia.edu/files/12345678/download"
            "?download_frd=1&verifier=expired-example",
            12345678,
        ),
    ],
)
def test_parse_file_ref_accepts_ids_paths_and_pasted_urls(ref, expected):
    assert parse_file_ref(ref) == expected


def test_parse_file_ref_rejects_input_with_no_id():
    with pytest.raises(FileError, match="Could not find a Canvas file id"):
        parse_file_ref("https://example.com/not-a-file")


async def test_download_never_sends_the_canvas_token():
    """The pre-signed URL is self-authenticating; leaking the bearer to the CDN
    would hand a third-party host full API access."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"payload")

    data = await filelib.download_unauthenticated(
        "https://cdn.inst-fs-iad-prod.inscloudgate.net/x?token=abc",
        transport=httpx.MockTransport(handler),
    )
    assert data == b"payload"
    assert "authorization" not in {k.lower() for k in seen[0].headers}


async def test_download_rejects_a_file_over_the_size_cap():
    handler = lambda r: httpx.Response(200, content=b"x" * 5000)  # noqa: E731
    with pytest.raises(FileError, match="over the"):
        await filelib.download_unauthenticated(
            "https://cdn.example/x", transport=httpx.MockTransport(handler), max_bytes=1000
        )


async def test_download_surfaces_an_http_failure():
    handler = lambda r: httpx.Response(403, content=b"nope")  # noqa: E731
    with pytest.raises(FileError, match="HTTP 403"):
        await filelib.download_unauthenticated(
            "https://cdn.example/x", transport=httpx.MockTransport(handler)
        )


def test_extract_text_reads_plain_text():
    out = extract_text(b"hello syllabus", "text/plain", "notes.txt")
    assert out.text == "hello syllabus"
    assert out.truncated is False


def test_extract_text_truncates_and_says_so():
    out = extract_text(b"x" * 5000, "text/plain", "big.txt", max_chars=100)
    assert out.truncated is True
    assert "truncated at 100 of 5,000 chars" in out.text


def test_extract_text_returns_metadata_not_an_empty_body_for_images():
    """An empty string would read as 'the file is blank'; a note is honest."""
    out = extract_text(b"\x89PNG\r\n", "image/png", "chart.png")
    assert out.text is None
    assert "No text extraction available" in out.note


def test_extract_text_reads_a_real_docx_round_trip():
    docx = pytest.importorskip("docx")
    import io

    document = docx.Document()
    document.add_paragraph("Problem Set 1")
    document.add_paragraph("Due Friday")
    buf = io.BytesIO()
    document.save(buf)

    out = extract_text(
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "ps1.docx",
    )
    assert "Problem Set 1" in out.text and "Due Friday" in out.text


def test_extract_text_reads_a_real_xlsx_round_trip():
    openpyxl = pytest.importorskip("openpyxl")
    import io

    wb = openpyxl.Workbook()
    wb.active.title = "Grades"
    wb.active.append(["assignment", "score"])
    wb.active.append(["PS1", 18])
    buf = io.BytesIO()
    wb.save(buf)

    out = extract_text(
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "grades.xlsx",
    )
    assert "### sheet: Grades" in out.text
    assert "PS1,18" in out.text
    assert out.note == "1 sheet(s)"


def test_content_type_wins_over_a_misleading_extension():
    """Canvas's content-type is authoritative; a .pdf name must not send plain
    text through the PDF parser."""
    out = extract_text(b"just words", "text/plain", "actually-text.pdf")
    assert out.text == "just words"


def test_generic_octet_stream_falls_back_to_the_extension():
    openpyxl = pytest.importorskip("openpyxl")
    import io

    wb = openpyxl.Workbook()
    wb.active.append(["a", 1])
    buf = io.BytesIO()
    wb.save(buf)

    out = extract_text(buf.getvalue(), "application/octet-stream", "sheet.xlsx")
    assert "a,1" in out.text


def test_strip_query_drops_the_capability_token_but_keeps_host_and_path():
    assert (
        filelib.strip_query("https://cdn.example/files/u/Slides.pdf?token=secret&download=1")
        == "https://cdn.example/files/u/Slides.pdf"
    )


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://cdn.example/files/u/Week%201%20Slides.pdf?token=x", "Week 1 Slides.pdf"),
        ("https://courseworks2.columbia.edu/files/9/download?download_frd=1", "canvas-file"),
        ("https://cdn.example/", "canvas-file"),
    ],
)
def test_filename_from_url_uses_the_last_segment_or_a_safe_default(url, expected):
    assert filelib.filename_from_url(url) == expected


# --- save_download: names can come from whoever uploaded the file -------------


@pytest.mark.parametrize(
    "filename,saved",
    [
        ("Week 1.pdf", "Week 1.pdf"),
        ("../../escaped.txt", "escaped.txt"),
        ("/etc/passwd", "passwd"),
        ("..\\..\\win.txt", "win.txt"),
        (".zshrc", "zshrc"),
        ("..", "canvas-file"),
        ("a\x00b.pdf", "ab.pdf"),
    ],
)
def test_save_keeps_the_file_in_the_folder(tmp_path, filename, saved):
    root = tmp_path / "downloads"
    out = filelib.save_download(root, "Astronomy", filename, b"x", False)
    assert out == (root / "Astronomy" / saved).resolve()
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == [root / "Astronomy" / saved]


@pytest.mark.parametrize("folder", ["..", "a/../../b", "/tmp", "link"])
def test_save_refuses_a_folder_outside_the_downloads_folder(tmp_path, folder):
    root = tmp_path / "downloads"
    root.mkdir()
    (root / "link").symlink_to(tmp_path)
    with pytest.raises(FileError, match="inside the downloads folder"):
        filelib.save_download(root, folder, "x.txt", b"x", False)


def test_save_overwrites_only_when_asked_and_never_through_a_link(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep")
    root = tmp_path / "downloads"
    filelib.save_download(root, "", "a.txt", b"1", False)
    with pytest.raises(FileError, match="already exists"):
        filelib.save_download(root, "", "a.txt", b"2", False)
    assert filelib.save_download(root, "", "a.txt", b"2", True).read_bytes() == b"2"
    (root / "b.txt").symlink_to(outside)
    with pytest.raises(FileError, match="not a regular file"):
        filelib.save_download(root, "", "b.txt", b"2", True)
    assert outside.read_bytes() == b"keep"


async def test_download_errors_never_repeat_the_signed_link():
    def handler(request):
        raise httpx.ConnectError(f"failed for {request.url}", request=request)

    with pytest.raises(FileError) as exc:
        await filelib.download_unauthenticated(
            "https://cdn.example/x?token=secret", transport=httpx.MockTransport(handler)
        )
    assert "secret" not in str(exc.value)
