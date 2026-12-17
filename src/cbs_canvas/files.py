"""Fetching and reading Canvas file attachments.

Canvas serves file *metadata* from /api/v1 but the bytes live elsewhere: the
download URL sits outside the API prefix, and Canvas's own `public_url` endpoint
mints a short-lived pre-signed link on Instructure's CDN. That link is
self-authenticating, so the bytes are fetched with **no Authorization header** --
the Canvas bearer token must never be sent to a third-party host.

Course material is mostly PDF, so text extraction focuses there, with xlsx/docx close
behind.
"""

from __future__ import annotations

import io
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

# A whole 8-page syllabus is ~30k chars; this keeps a big reading from flooding
# the context window while still returning something useful.
DEFAULT_MAX_CHARS = 20_000

# Rendering a scanned page for the model to *look* at costs roughly
# (width*height)/750 tokens, so ~650 at a 1000px long edge. Keep the default
# page count low; a whole scanned textbook chapter would swamp the context.
DEFAULT_RENDER_PAGES = 5
RENDER_LONG_EDGE = 1000
RENDER_QUALITY = 70

# Refuse to pull a huge binary into memory just to discover it has no text.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024

_FILE_ID = re.compile(r"/files/(\d+)")


class FileError(RuntimeError):
    """The file could not be fetched or its text could not be read."""


@dataclass(frozen=True)
class FetchedFile:
    filename: str
    content_type: str
    size: int
    text: str | None
    truncated: bool
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "filename": self.filename,
            "content_type": self.content_type,
            "size_bytes": self.size,
        }
        if self.text is not None:
            out["text"] = self.text
            out["truncated"] = self.truncated
        if self.note:
            out["note"] = self.note
        return out


def parse_file_ref(ref: str | int) -> int:
    """Accept a file id, a /files/<id> path, or a full CourseWorks URL.

    Users paste the URL straight out of the browser -- often carrying a
    `verifier` query param -- so accepting only a bare id would make the tool
    feel broken exactly when it is most needed.
    """
    if isinstance(ref, int):
        return ref
    text = str(ref).strip()
    if text.isdigit():
        return int(text)
    match = _FILE_ID.search(text)
    if match:
        return int(match.group(1))
    raise FileError(
        f"Could not find a Canvas file id in {text!r}. Pass a numeric id, a "
        "'/files/<id>' path, or a courseworks2.columbia.edu file URL."
    )


def strip_query(url: str) -> str:
    """Drop the query string: a pre-signed link's token is a capability and must
    not be echoed into the conversation, but the host and path are useful."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else parts.path


def filename_from_url(url: str) -> str:
    """Last path segment of a URL, for when no Content-Disposition names the file."""
    segment = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    name = unquote(segment).strip()
    return name if name and name != "download" else "canvas-file"


async def download_unauthenticated(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> bytes:
    """Fetch a pre-signed URL with no credentials attached.

    The URL already carries its own capability token. Sending the Canvas bearer
    here would leak it to Instructure's CDN for no benefit, so this deliberately
    builds a bare client rather than reusing the authenticated one.
    """
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=httpx.Timeout(60.0, connect=10.0), transport=transport
    ) as client:
        try:
            async with client.stream("GET", url) as response:
                if not response.is_success:
                    raise FileError(f"Download failed with HTTP {response.status_code}.")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > max_bytes:
                        raise FileError(f"File is over the {max_bytes:,}-byte limit.")
                return bytes(data)
        except httpx.RequestError as exc:
            # Not str(exc) alone: the link is itself a credential, so never echo it.
            raise FileError(f"Could not download the file ({type(exc).__name__}).") from None


def save_download(root: Path, folder: str, filename: str, data: bytes, overwrite: bool) -> Path:
    """Write a file inside ``root`` and nowhere else.

    Both names can come from someone else (the model, or whoever uploaded the file),
    so the filename loses any directories and the resolved folder must stay in root.
    """
    root = root.expanduser().resolve()
    target_dir = (root / folder).resolve()
    if not target_dir.is_relative_to(root):
        raise FileError("The folder must be inside the downloads folder.")
    name = re.sub(r"[\x00-\x1f]", "", filename.replace("\\", "/")).rsplit("/", 1)[-1]
    name = name.strip().lstrip(".") or "canvas-file"
    target = target_dir / name
    if target.is_symlink() or target.is_dir():
        raise FileError(f"{name} already exists and is not a regular file.")
    if target.exists() and not overwrite:
        raise FileError(f"{name} already exists; pass overwrite=true to replace it.")
    target_dir.mkdir(parents=True, exist_ok=True)
    # Write beside it and rename, so a failure never leaves half a file.
    fd, tmp = tempfile.mkstemp(prefix=".cbs-canvas-", dir=target_dir)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def _pdf_text(data: bytes) -> tuple[str, str | None]:
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - dependency is declared
        raise FileError("Reading PDFs requires the 'pypdf' package.") from None
    reader = PdfReader(io.BytesIO(data))
    pages = [(p.extract_text() or "").strip() for p in reader.pages]
    text = "\n\n".join(p for p in pages if p)
    if not text:
        # Scanned handouts are images in a PDF wrapper; say so rather than
        # returning an empty string the model would read as "the file is blank".
        return "", (
            f"{len(reader.pages)} pages, but no extractable text -- this is a scanned "
            "image. Call read_file_pages on this file to read it visually."
        )
    return text, f"{len(reader.pages)} pages"


def _docx_text(data: bytes) -> tuple[str, str | None]:
    try:
        import docx  # python-docx
    except ImportError:  # pragma: no cover
        raise FileError("Reading .docx requires the 'python-docx' package.") from None
    document = docx.Document(io.BytesIO(data))
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts), None


def _xlsx_text(data: bytes) -> tuple[str, str | None]:
    try:
        from openpyxl import load_workbook
    except ImportError:  # pragma: no cover
        raise FileError("Reading .xlsx requires the 'openpyxl' package.") from None
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    chunks = []
    for sheet in workbook.worksheets:
        rows = []
        for row in sheet.iter_rows(values_only=True):
            if row and any(c is not None for c in row):
                rows.append(",".join("" if c is None else str(c) for c in row))
        if rows:
            chunks.append(f"### sheet: {sheet.title}\n" + "\n".join(rows))
    return "\n\n".join(chunks), f"{len(workbook.worksheets)} sheet(s)"


# (content-type marker, filename extensions, extractor). The content-type is
# authoritative; extensions are only a fallback for the generic
# application/octet-stream Canvas sometimes reports.
_EXTRACTORS = (
    ("pdf", (".pdf",), _pdf_text),
    ("wordprocessingml.document", (".docx",), _docx_text),
    ("spreadsheetml.sheet", (".xlsx",), _xlsx_text),
)

_TEXTUAL = ("text/", "json", "xml", "csv", "javascript")


def extract_text(
    data: bytes, content_type: str, filename: str, *, max_chars: int = DEFAULT_MAX_CHARS
) -> FetchedFile:
    """Turn raw bytes into readable text, or explain why that isn't possible."""
    ctype = (content_type or "").lower()
    name = filename or "file"
    note: str | None = None
    text: str | None = None

    lowered = name.lower()
    extractor = next((fn for marker, _, fn in _EXTRACTORS if marker in ctype), None)
    if extractor is None and any(token in ctype for token in _TEXTUAL):
        extractor = None  # plain text handled below
    elif extractor is None and ctype in ("", "application/octet-stream"):
        # Canvas occasionally reports a generic type; trust the extension then.
        extractor = next((fn for _, exts, fn in _EXTRACTORS if lowered.endswith(exts)), None)

    if extractor is not None:
        text, note = extractor(data)
    else:
        if any(token in ctype for token in _TEXTUAL):
            text = data.decode("utf-8", errors="replace")
        else:
            # Images, legacy .doc/.xls, archives: no text to give, so return the
            # facts instead of a misleading empty body.
            return FetchedFile(
                filename=name,
                content_type=content_type,
                size=len(data),
                text=None,
                truncated=False,
                note=f"No text extraction available for {content_type or 'this type'}.",
            )

    truncated = len(text) > max_chars
    if truncated:
        text = (
            text[:max_chars].rstrip() + f"\n\n… [truncated at {max_chars:,} of {len(text):,} chars]"
        )
    return FetchedFile(
        filename=name,
        content_type=content_type,
        size=len(data),
        text=text,
        truncated=truncated,
        note=note,
    )


def is_pdf(content_type: str, filename: str) -> bool:
    return "pdf" in (content_type or "").lower() or (filename or "").lower().endswith(".pdf")


def render_pdf_pages(
    data: bytes,
    *,
    first_page: int = 1,
    max_pages: int = DEFAULT_RENDER_PAGES,
    long_edge: int = RENDER_LONG_EDGE,
) -> tuple[list[bytes], int]:
    """Rasterize PDF pages to JPEG so a vision model can read them.

    This is the answer to scanned course material. Rather than bolting on OCR --
    which needs a system binary, and mangles the tables and charts in
    handouts -- hand the page to the model as an image and let it read
    the layout directly. Returns (jpeg_bytes_per_page, total_pages_in_document).
    """
    try:
        import pypdfium2 as pdfium
        from PIL import Image as PILImage  # noqa: F401  (pypdfium2 renders via Pillow)
    except ImportError:  # pragma: no cover - dependency is declared
        raise FileError("Rendering PDF pages requires 'pypdfium2' and 'pillow'.") from None

    document = pdfium.PdfDocument(io.BytesIO(data))
    total = len(document)
    start = max(1, first_page) - 1
    pages: list[bytes] = []
    for index in range(start, min(start + max_pages, total)):
        image = document[index].render(scale=1.4).to_pil().convert("RGB")
        width, height = image.size
        if max(width, height) > long_edge:
            ratio = long_edge / max(width, height)
            image = image.resize((int(width * ratio), int(height * ratio)))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=RENDER_QUALITY, optimize=True)
        pages.append(buffer.getvalue())
    return pages, total
