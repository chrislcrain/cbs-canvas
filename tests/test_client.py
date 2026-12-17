from __future__ import annotations

import os

import httpx
import pytest

from cbs_canvas.client import (
    ENV_KEYS,
    CanvasAuthError,
    CanvasClient,
    CanvasConfig,
    CanvasError,
    _flatten_params,
    _next_link,
    load_env_file,
)

CONFIG = CanvasConfig(base_url="https://courseworks2.columbia.edu", token="tok")


def make_client(handler) -> CanvasClient:
    return CanvasClient(CONFIG, transport=httpx.MockTransport(handler))


def test_flatten_params_expands_lists_to_bracket_form():
    assert _flatten_params({"include": ["term", "teachers"]}) == [
        ("include[]", "term"),
        ("include[]", "teachers"),
    ]


def test_flatten_params_lowercases_bools_and_drops_none():
    assert _flatten_params({"a": True, "b": False, "c": None}) == [("a", "true"), ("b", "false")]


def test_next_link_parses_canvas_link_header():
    header = (
        '<https://x/api/v1/courses?page=1>; rel="current",'
        '<https://x/api/v1/courses?page=2>; rel="next"'
    )
    assert _next_link(header) == "https://x/api/v1/courses?page=2"
    assert _next_link('<https://x>; rel="current"') is None


@pytest.mark.parametrize("bad", ["https://evil.example/steal", "//evil.example", "/a/../../b"])
async def test_absolute_or_traversal_paths_are_rejected(bad):
    """A crafted tool argument must not be able to send the bearer token off-host."""
    client = make_client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(CanvasError):
        await client.get(bad)


async def test_get_targets_the_v1_api_and_sends_bearer_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"id": 1})

    assert await make_client(handler).get("/courses/1") == {"id": 1}
    assert seen["url"] == "https://courseworks2.columbia.edu/api/v1/courses/1"
    assert seen["auth"] == "Bearer tok"


async def test_paginate_follows_next_links_and_concatenates():
    pages = {
        "1": (
            [{"id": 1}, {"id": 2}],
            '<https://courseworks2.columbia.edu/api/v1/courses?page=2>; rel="next"',
        ),
        "2": ([{"id": 3}], ""),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        body, link = pages[page]
        return httpx.Response(200, json=body, headers={"Link": link} if link else {})

    assert await make_client(handler).paginate("/courses") == [{"id": 1}, {"id": 2}, {"id": 3}]


async def test_paginate_stops_at_limit_without_fetching_more_pages():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json=[{"id": 1}, {"id": 2}],
            headers={"Link": '<https://courseworks2.columbia.edu/api/v1/x?page=2>; rel="next"'},
        )

    assert await make_client(handler).paginate("/courses", limit=2) == [{"id": 1}, {"id": 2}]
    assert len(calls) == 1


async def test_paginate_respects_max_pages_backstop():
    """An endpoint that always advertises a next page must still terminate."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"id": 1}],
            headers={"Link": '<https://courseworks2.columbia.edu/api/v1/x?page=9>; rel="next"'},
        )

    assert len(await make_client(handler).paginate("/courses", max_pages=3)) == 3


async def test_paginate_returns_non_list_payloads_untouched():
    handler = lambda r: httpx.Response(200, json={"wrapped": [1, 2]})  # noqa: E731
    assert await make_client(handler).paginate("/x") == {"wrapped": [1, 2]}


async def test_401_explains_how_to_fix_the_token():
    handler = lambda r: httpx.Response(  # noqa: E731
        401, json={"errors": [{"message": "Invalid access token."}]}
    )
    with pytest.raises(CanvasAuthError, match="profile/settings"):
        await make_client(handler).get("/courses")


async def test_403_rate_limit_is_distinguished_from_permission_denial():
    limited = lambda r: httpx.Response(403, text="403 Forbidden (Rate Limit Exceeded)")  # noqa: E731
    with pytest.raises(CanvasError, match="rate limit"):
        await make_client(limited).get("/courses")

    denied = lambda r: httpx.Response(403, json={"status": "unauthorized"})  # noqa: E731
    with pytest.raises(CanvasError, match="Not permitted"):
        await make_client(denied).get("/courses")


async def test_404_names_the_path():
    handler = lambda r: httpx.Response(404, json={"errors": [{"message": "not found"}]})  # noqa: E731
    with pytest.raises(CanvasError, match="/api/v1/courses/99"):
        await make_client(handler).get("/courses/99")


async def test_network_failure_is_wrapped():
    def handler(request):
        raise httpx.ConnectError("dns", request=request)

    with pytest.raises(CanvasError, match="Could not reach"):
        await make_client(handler).get("/courses")


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    """No Canvas settings, and an empty project folder in place of the real one."""
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "")  # so monkeypatch restores whatever the loader sets
        monkeypatch.delenv(key)
    monkeypatch.setattr("cbs_canvas.client.load_env_file", lambda: load_env_file(tmp_path))
    return tmp_path


def test_config_requires_a_token(clean_env):
    with pytest.raises(CanvasAuthError, match="CANVAS_API_TOKEN"):
        CanvasConfig.from_env()


def test_config_reads_env_file_and_ignores_unrelated_names(clean_env, monkeypatch):
    monkeypatch.delenv("UNRELATED", raising=False)
    (clean_env / ".env").write_text(
        '# note\nexport CANVAS_API_TOKEN="secret"\nUNRELATED=x\n'
        "CANVAS_BASE_URL=https://Canvas.Example.edu/\n"
    )
    config = CanvasConfig.from_env()
    assert (config.token, config.base_url) == ("secret", "https://canvas.example.edu")
    assert "UNRELATED" not in os.environ
    assert "secret" not in repr(config)


def test_env_file_never_overrides_a_real_environment_variable(clean_env, monkeypatch):
    (clean_env / ".env").write_text("CANVAS_API_TOKEN=from_file\n")
    monkeypatch.setenv("CANVAS_API_TOKEN", "from_shell")
    assert CanvasConfig.from_env().token == "from_shell"


@pytest.mark.parametrize("url", ["http://canvas.example.edu", "canvas.example.edu", "https://x/y"])
def test_base_url_must_be_a_plain_https_site(url):
    with pytest.raises(CanvasError, match="CANVAS_BASE_URL"):
        CanvasConfig(token="tok", base_url=url)


@pytest.mark.parametrize(
    "path",
    ["/%2e%2e/%2e%2e/login", "/a/%252e%252e/b", "/a\\..\\b", "/login/session_token",
     "/courses/1/external_tools/sessionless_launch", "/x/session%5Ftoken"],
)
async def test_encoded_traversal_and_sign_in_links_are_rejected(path):
    seen = []
    client = make_client(lambda r: seen.append(r) or httpx.Response(200, json={}))
    with pytest.raises(CanvasError):
        await client.get(path)
    assert seen == []


async def test_paginate_never_follows_a_link_to_another_host():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        link = '<https://courseworks2.columbia.edu.evil.example/x>; rel="next"'
        return httpx.Response(200, json=[{"id": 1}], headers={"Link": link})

    with pytest.raises(CanvasError, match="another host"):
        await make_client(handler).paginate("/courses")
    assert seen == ["courseworks2.columbia.edu"]


# --- download ---------------------------------------------------------------

FILE = "https://courseworks2.columbia.edu/files/5/download?download_frd=1"


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("5", FILE),
        ("/files/5", FILE),
        ("/courses/1/files/5?wrap=1", FILE),
        ("HTTPS://CourseWorks2.Columbia.edu/files/5/download", FILE),
        ("/files/5/download?verifier=abc", FILE + "&verifier=abc"),
        ("/files/5/download?verifier=a%26b%3Dc&return_to=x", FILE),
    ],
)
def test_download_url_is_rebuilt_from_the_file_id(ref, expected):
    assert make_client(lambda r: httpx.Response(200)).download_url(ref) == expected


@pytest.mark.parametrize(
    "ref",
    [
        "https://evil.example/files/1/download",
        "//evil.example/files/1/download",
        "http://courseworks2.columbia.edu/files/1/download",
        "https://courseworks2.columbia.edu@evil.example/files/1",
        "https://courseworks2.columbia.edu/login/session_token",
        "/login/session_token?x=/files/1",
        "/login/session_token/files/1",
        "/files/../login",
        "/api/v1/users/self",
        "not-a-file",
    ],
)
def test_download_url_accepts_only_files_on_the_canvas_host(ref):
    with pytest.raises(CanvasError):
        make_client(lambda r: httpx.Response(200)).download_url(ref)


async def test_download_sends_the_token_to_canvas_and_strips_it_on_the_cdn_hop():
    """Canvas's /download answers 302 to a pre-signed CDN link. The token must go
    with the first request (that is what authenticates it) and must NOT follow the
    redirect off-host."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "courseworks2.columbia.edu":
            return httpx.Response(
                302, headers={"location": "https://cdn.inscloudgate.net/files/u/Slides.pdf?token=x"}
            )
        return httpx.Response(
            200,
            content=b"%PDF-1.4 ...",
            headers={
                "content-type": "application/pdf; charset=binary",
                "content-disposition": 'attachment; filename="Week 1 Slides.pdf"',
            },
        )

    client = make_client(handler)
    out = await client.download("https://courseworks2.columbia.edu/files/9/download?download_frd=1")

    assert [r.url.host for r in seen] == ["courseworks2.columbia.edu", "cdn.inscloudgate.net"]
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert "authorization" not in seen[1].headers
    assert seen[0].headers["accept"] == "*/*"
    assert out.data == b"%PDF-1.4 ..."
    assert out.content_type == "application/pdf"
    assert out.filename == "Week 1 Slides.pdf"
    assert out.url == "https://cdn.inscloudgate.net/files/u/Slides.pdf?token=x"


async def test_download_reads_rfc5987_filenames():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"x",
            headers={"content-disposition": "attachment; filename*=UTF-8''R%C3%A9sum%C3%A9.pdf"},
        )

    out = await make_client(handler).download("1")
    assert out.filename == "Résumé.pdf"


async def test_download_stops_at_the_byte_cap():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 5000)

    with pytest.raises(CanvasError, match="download limit"):
        await make_client(handler).download("1", max_bytes=1000)


async def test_download_surfaces_canvas_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"errors": [{"message": "unauthorized"}]})

    with pytest.raises(CanvasError, match="Not permitted"):
        await make_client(handler).download("1")
