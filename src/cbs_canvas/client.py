"""Read-only HTTP client for the Canvas LMS REST API."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from .scope import ENV as SCOPE_ENV
from .scope import CourseScope

DEFAULT_BASE_URL = "https://courseworks2.columbia.edu"
API_PREFIX = "/api/v1"

# Canvas returns up to 100 records per page; anything higher is silently clamped.
MAX_PER_PAGE = 100
DEFAULT_MAX_PAGES = 10

_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')

# Canvas's own download endpoint; the browser-style URL users paste looks like this.
_FILE_PATH = re.compile(r"/?(?:(?:courses|groups|users)/\d+/)?files/(\d+)(?:/download)?/?")
_VERIFIER = re.compile(r"[A-Za-z0-9_-]+")
# Where a request names a course: in its path, or as a "course_<id>" context code.
_COURSE_IN_PATH = re.compile(r"(?:^|/)courses/(\d+)(?=/|$)")
_COURSE_CODE = re.compile(r"^course_(\d+)$")
# Lists whose rows are courses themselves, so a row's own id is the course id.
_COURSE_LIST = re.compile(r"^/(?:users/[^/]+/(?:favorites/)?)?courses/?$")

# GET endpoints that answer with a link that signs someone in, rather than with data.
_SIGN_IN_PATHS = ("session_token", "sessionless_launch")
# A file download is read in chunks, so the cap is on what is kept, not what the
# server could send. 200 MiB covers any lecture recording short of raw video.
MAX_FILE_BYTES = 200 * 1024 * 1024


class CanvasError(RuntimeError):
    """An API call failed in a way worth explaining to the model."""


class CanvasAuthError(CanvasError):
    """The token is missing, expired, or lacks the needed scope."""


ENV_KEYS = ("CANVAS_API_TOKEN", "CANVAS_BASE_URL", "CANVAS_DOWNLOAD_DIR", SCOPE_ENV)


def load_env_file(root: Path | None = None) -> None:
    """Read this project's settings from its .env file, if there is one.

    MCP clients start servers without the user's shell environment, so a token
    exported there never arrives. Real environment variables win, and other names
    in the file are ignored.
    """
    path = (root or Path(__file__).resolve().parents[2]) / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() in ENV_KEYS:
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


@dataclass(frozen=True)
class CanvasConfig:
    token: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL

    def __post_init__(self) -> None:
        if not self.token.strip():
            raise CanvasAuthError(
                "No Canvas token. Set CANVAS_API_TOKEN to a token made at "
                "<base_url>/profile/settings -> Approved Integrations."
            )
        parts = urlsplit(self.base_url)
        if parts.scheme != "https" or not parts.netloc or parts.path.strip("/") or parts.query:
            raise CanvasError("CANVAS_BASE_URL must look like https://canvas.school.edu")
        object.__setattr__(self, "base_url", f"https://{parts.netloc.lower()}")
        object.__setattr__(self, "token", self.token.strip())

    @classmethod
    def from_env(cls) -> CanvasConfig:
        load_env_file()
        return cls(
            token=os.environ.get("CANVAS_API_TOKEN", ""),
            base_url=os.environ.get("CANVAS_BASE_URL") or DEFAULT_BASE_URL,
        )


@dataclass(frozen=True)
class DownloadedFile:
    """The bytes of one Canvas file plus what the response said about them."""

    data: bytes
    content_type: str
    filename: str | None
    url: str  # where the bytes finally came from (after redirects)


def _validate_path(path: str) -> str:
    """Reject anything that would send the token somewhere other than the Canvas host.

    Callers pass API-relative paths like ``/courses``. An absolute URL, a
    protocol-relative ``//evil.example`` or a traversal segment would let a
    crafted tool argument redirect the bearer token off-host, so none are allowed.
    """
    # Parse before normalising: prepending "/" to "https://evil.example" would hide
    # the scheme inside the path component and defeat the check below.
    parts = urlsplit(path)
    if parts.scheme or parts.netloc:
        raise CanvasError(f"Path must be relative to {API_PREFIX}, not an absolute URL: {path!r}")
    if not parts.path.startswith("/"):
        parts = parts._replace(path="/" + parts.path)
    # Decode fully first: "%2e%2e" and "%252e" are ".." to a server that decodes them.
    decoded, previous = parts.path, None
    while decoded != previous:
        decoded, previous = unquote(decoded), decoded
    segments = decoded.replace("\\", "/").split("/")
    if ".." in segments:
        raise CanvasError(f"Path may not contain '..' segments: {path!r}")
    if any(s.lower() in _SIGN_IN_PATHS for s in segments):
        raise CanvasError("That endpoint returns a sign-in link, so this server does not call it.")
    return parts.path if not parts.query else f"{parts.path}?{parts.query}"


def _flatten_params(params: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Expand list values into Canvas's repeated ``include[]=a&include[]=b`` form."""
    if not params:
        return []
    out: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            name = key if key.endswith("[]") else f"{key}[]"
            out.extend((name, str(v)) for v in value if v is not None)
        elif isinstance(value, bool):
            out.append((key, "true" if value else "false"))
        else:
            out.append((key, str(value)))
    return out


def _course_ids_named(path: str, params: dict[str, Any] | None) -> set[int]:
    """Every course id a request names, in its path, its query or its parameters."""
    parts = urlsplit(path)
    decoded = unquote(parts.path)
    found = {int(m) for m in _COURSE_IN_PATH.findall(decoded)}
    values: list[Any] = [v for vs in parse_qs(parts.query).values() for v in vs]
    for value in (params or {}).values():
        values.extend(value if isinstance(value, (list, tuple)) else [value])
    for value in values:
        if match := _COURSE_CODE.match(str(value).strip()):
            found.add(int(match.group(1)))
    return found


def _row_course_id(row: Any, *, is_course: bool) -> int | None:
    """The course a row of a list belongs to, when it says."""
    if not isinstance(row, dict):
        return None
    if is_course:
        return row.get("id") if isinstance(row.get("id"), int) else None
    if isinstance(row.get("course_id"), int):
        return row["course_id"]
    if match := _COURSE_CODE.match(str(row.get("context_code") or "")):
        return int(match.group(1))
    if str(row.get("context_type") or "").lower() == "course" and isinstance(
        row.get("context_id"), int
    ):
        return row["context_id"]
    return None


class CanvasClient:
    """Issues GET requests only. There is no write path in this class by design.

    With a ``scope``, excluded courses cannot be read: a request that names one is
    refused, and rows that belong to one are dropped from every other list.
    """

    def __init__(
        self,
        config: CanvasConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        scope: CourseScope | None = None,
    ) -> None:
        self._config = config
        self._scope = scope
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            headers={
                "Authorization": f"Bearer {config.token}",
                "Accept": "application/json",
                "User-Agent": "cbs-canvas",
            },
        )

    @property
    def base_url(self) -> str:
        return self._config.base_url

    async def aclose(self) -> None:
        await self._client.aclose()

    def _url(self, path: str) -> str:
        return f"{self._config.base_url}{API_PREFIX}{_validate_path(path)}"

    async def excluded_course_ids(self) -> frozenset[int]:
        """Ids of the courses this client's scope leaves out (empty without a scope)."""
        if not self._scope:
            return frozenset()
        return await self._scope.excluded_ids(self._every_course)

    async def _every_course(self) -> list[Any]:
        """The raw course list, read without the scope, to learn what it excludes."""
        found = await self._collect(
            self._url("/courses"), [("per_page", str(MAX_PER_PAGE))], None, DEFAULT_MAX_PAGES
        )
        return found if isinstance(found, list) else []

    async def _refuse_excluded(self, path: str, params: dict[str, Any] | None) -> frozenset[int]:
        excluded = await self.excluded_course_ids()
        if named := sorted(excluded & _course_ids_named(path, params)):
            raise CanvasError(f"Course {named[0]} is excluded on this installation ({SCOPE_ENV}).")
        return excluded

    @staticmethod
    def _visible(payload: Any, path: str, excluded: frozenset[int]) -> Any:
        """Drop the rows of a list that belong to an excluded course."""
        if not excluded or not isinstance(payload, list):
            return payload
        is_course = bool(_COURSE_LIST.match(urlsplit(path).path.rstrip("/") or "/"))
        return [r for r in payload if _row_course_id(r, is_course=is_course) not in excluded]

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """Fetch a single resource or one page of a collection."""
        url = self._url(path)
        excluded = await self._refuse_excluded(path, params)
        response = await self._request(url, _flatten_params(params))
        return self._visible(response.json(), path, excluded)

    async def paginate(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        limit: int | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> list[Any]:
        """Follow Canvas ``Link: rel="next"`` headers and concatenate the pages.

        ``limit`` stops early once enough records are collected; ``max_pages`` is a
        hard backstop so a large course can never spool an unbounded response into
        the model's context.
        """
        merged = dict(params or {})
        merged.setdefault("per_page", min(limit or MAX_PER_PAGE, MAX_PER_PAGE))
        url = self._url(path)
        excluded = await self._refuse_excluded(path, params)
        found = await self._collect(url, _flatten_params(merged), limit, max_pages)
        return self._visible(found, path, excluded)

    async def _collect(
        self,
        url: str | None,
        query: list[tuple[str, str]] | None,
        limit: int | None,
        max_pages: int,
    ) -> Any:
        items: list[Any] = []

        for _ in range(max_pages):
            if url is None:
                break
            response = await self._request(url, query)
            payload = response.json()
            if not isinstance(payload, list):
                # A few endpoints wrap the collection in a single-key object.
                return payload
            items.extend(payload)
            if limit is not None and len(items) >= limit:
                return items[:limit]
            url = _next_link(response.headers.get("link", ""))
            if url and not url.startswith(f"{self._config.base_url}/"):
                raise CanvasError("Canvas returned a next-page link on another host.")
            # The next-page URL already carries the full query string.
            query = None

        return items[:limit] if limit is not None else items

    def download_url(self, ref: str) -> str:
        """Turn a file id, a Canvas file path or a Canvas file link into a download URL.

        This URL is fetched with the token, so only files are accepted, and the URL is
        rebuilt from the id instead of being passed through. Other pages on the same
        host include ones that turn a token into a signed-in browser session.
        """
        text = str(ref).strip()
        parts = urlsplit(text)
        if parts.scheme or parts.netloc:
            base = urlsplit(self._config.base_url)
            if (parts.scheme.lower(), parts.netloc.lower()) != (base.scheme, base.netloc):
                raise CanvasError(f"The link must be on {self._config.base_url}.")
        match = re.fullmatch(r"(\d+)", text) or _FILE_PATH.fullmatch(parts.path)
        if match is None:
            raise CanvasError(
                "Not a Canvas file: pass a file id, a '/files/<id>' path, or a link to a file."
            )
        url = f"{self._config.base_url}/files/{match.group(1)}/download?download_frd=1"
        # Links to submission attachments only open with their verifier.
        verifier = parse_qs(parts.query).get("verifier", [""])[0]
        return f"{url}&verifier={verifier}" if _VERIFIER.fullmatch(verifier) else url

    async def download(self, ref: str, *, max_bytes: int = MAX_FILE_BYTES) -> DownloadedFile:
        """GET a file's bytes from Canvas with the bearer token attached.

        This is the ``curl -H "Authorization: Bearer $TOKEN" <download url>`` path:
        Canvas answers its own ``/files/<id>/download`` with a redirect to a
        pre-signed CDN link. httpx strips the Authorization header on that
        cross-host hop, so the token still never reaches the CDN.
        """
        url = self.download_url(ref)
        await self._refuse_excluded(urlsplit(str(ref).strip()).path, None)
        try:
            async with self._client.stream(
                "GET", url, headers={"Accept": "*/*"}, follow_redirects=True
            ) as response:
                if not response.is_success:
                    await response.aread()
                    raise _to_error(response)
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise CanvasError(f"File exceeds the {max_bytes:,}-byte download limit.")
                    chunks.append(chunk)
                return DownloadedFile(
                    data=b"".join(chunks),
                    content_type=response.headers.get("content-type", "").split(";")[0].strip(),
                    filename=_content_disposition_filename(
                        response.headers.get("content-disposition", "")
                    ),
                    url=str(response.url),
                )
        except httpx.RequestError as exc:
            raise CanvasError(f"Could not download from {self._config.base_url}: {exc}") from exc

    async def _request(self, url: str, params: list[tuple[str, str]] | None) -> httpx.Response:
        try:
            response = await self._client.get(url, params=params)
        except httpx.RequestError as exc:
            raise CanvasError(f"Could not reach {self._config.base_url}: {exc}") from exc

        if response.is_success:
            return response
        raise _to_error(response)


def _next_link(link_header: str) -> str | None:
    match = _LINK_NEXT.search(link_header or "")
    return match.group(1) if match else None


def _content_disposition_filename(header: str) -> str | None:
    """Pull the filename out of ``attachment; filename="x.pdf"; filename*=UTF-8''x.pdf``."""
    if not header:
        return None
    message = Message()
    message["content-disposition"] = header
    name = (message.get_filename() or "").strip()
    return name or None


def _to_error(response: httpx.Response) -> CanvasError:
    status = response.status_code
    detail = _extract_message(response)

    if status == 401:
        return CanvasAuthError(
            "Canvas rejected the token (401). It may be expired, revoked, or from a "
            f"different Canvas instance. Regenerate one at {response.url.scheme}://"
            f"{response.url.host}/profile/settings. {detail}".strip()
        )
    if status == 403:
        # Canvas overloads 403 for both permission denial and rate limiting.
        if "rate limit" in detail.lower() or response.headers.get("x-rate-limit-remaining") == "0":
            return CanvasError("Canvas rate limit exceeded (403). Wait a moment and retry.")
        return CanvasError(f"Not permitted (403). Your enrollment may not grant access. {detail}")
    if status == 404:
        return CanvasError(
            f"Not found (404): {response.url.path}. Check the id, or confirm you are "
            f"enrolled in that course. {detail}".strip()
        )
    return CanvasError(f"Canvas returned HTTP {status} for {response.url.path}. {detail}".strip())


def _extract_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200].strip()
    if isinstance(body, dict):
        errors = body.get("errors") or body.get("message")
        if isinstance(errors, list):
            parts = [e.get("message", str(e)) if isinstance(e, dict) else str(e) for e in errors]
            return "; ".join(p for p in parts if p)
        if errors:
            return str(errors)
    return ""
