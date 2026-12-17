"""Finding the files a course document points at.

An assignment's description can be empty while the instructions sit in a PDF that the
syllabus names ("Case: Harbor"). The assignment list shows none of that. File naming
differs between courses, so instead of guessing from names this follows references:
which files does a document link to or mention?
"""

from __future__ import annotations

import re
from typing import Any

# Canvas links files as /files/<id> or /courses/<cid>/files/<id>.
_HREF_FILE_ID = re.compile(r"/files/(\d+)")

# Leading session numbers ("01Harbor.pdf") and the extension are noise when
# matching a filename against prose that says "Case: Harbor".
_STEM_STRIP = re.compile(r"^\d+|\.[A-Za-z0-9]+$")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9&'\-]{3,}")

# Short stems would match ordinary prose. 4 keeps names like
# "Mill" while excluding 3-letter noise.
MIN_STEM_LEN = 4


def file_ids_in_html(html: str | None) -> list[int]:
    """Pull Canvas file ids out of an HTML body's links.

    Must run before the HTML is flattened to text: stripping tags discards the
    hrefs, which is where the file reference lives.
    """
    if not html:
        return []
    seen: dict[int, None] = {}
    for match in _HREF_FILE_ID.finditer(html):
        seen.setdefault(int(match.group(1)), None)
    return list(seen)


def file_stem(display_name: str) -> str:
    """'01Harbor.pdf' -> 'harbor'; the part a human would actually write."""
    return _STEM_STRIP.sub("", display_name or "").strip().lower()


def files_named_in_text(text: str, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the files whose name appears in ``text``.

    Matching is on whole alphabetic words so a stem like 'mill' does not fire on
    'mills of'-style prose, and short stems are skipped entirely.
    """
    if not text:
        return []
    words = {w.lower() for w in _WORD.findall(text)}
    hits = []
    for entry in files:
        stem = file_stem(entry.get("display_name") or "")
        if len(stem) < MIN_STEM_LEN:
            continue
        # A stem may itself be multi-word ("samplereleaseform"); match on its
        # leading word run, which is what prose tends to use.
        head = _WORD.match(stem)
        if head and head.group(0) in words:
            hits.append(entry)
    return hits


def looks_like_syllabus(display_name: str) -> bool:
    return "syll" in (display_name or "").lower()
