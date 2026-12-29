from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vezina.web.app import NOT_FOUND_PAGE, SECURITY_HEADERS, STATIC_DIR, make_app

CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"


@pytest.fixture
async def client() -> AsyncIterator[TestClient[web.Request, web.Application]]:
    bot: Any = SimpleNamespace(name="bot", db=None)  # no path here is a token: no lookup
    async with TestClient(TestServer(make_app(bot))) as client:
        yield client


def assert_secured(response: Any, cache: str = "no-store") -> None:
    assert response.headers["Content-Security-Policy"] == CSP
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["Cache-Control"] == cache
    assert response.headers["Server"] == ""  # no aiohttp or Python version


def test_security_headers_are_the_strict_set():
    assert SECURITY_HEADERS["Content-Security-Policy"] == CSP


async def test_healthz(client):
    response = await client.get("/healthz")
    assert response.status == 200
    assert await response.text() == "ok"
    assert_secured(response)


async def test_static_css_from_the_package(client):
    response = await client.get("/static/style.css")
    assert response.status == 200
    assert response.content_type == "text/css"
    assert "prefers-color-scheme" in await response.text()
    assert_secured(response, cache="no-cache")


async def test_static_page_script_from_the_package(client):
    response = await client.get("/static/page.js")
    assert response.status == 200
    # nosniff: a browser runs it only when served as JavaScript
    assert response.content_type in ("text/javascript", "application/javascript")
    assert "X-Vezina-Bet" in await response.text()  # the API's write header
    assert_secured(response, cache="no-cache")


def test_the_csp_allows_no_inline_script_or_style():
    csp = SECURITY_HEADERS["Content-Security-Policy"]
    assert "unsafe" not in csp and "script-src" not in csp and "style-src" not in csp


def test_the_page_script_loads_nothing_from_elsewhere():
    script = (STATIC_DIR / "page.js").read_text()
    # no other site, no HTML parsed from data, no eval
    for banned in ("http://", "https://", "innerHTML", "outerHTML", "eval(", "new Function"):
        assert banned not in script
    css = (STATIC_DIR / "style.css").read_text()
    assert "@import" not in css and "url(" not in css


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/jifojwoi",
        "/jifojwoi/api/status",
        "/static/missing.css",
        "/static/",
        "/static/../app.py",
        "/static/%2e%2e/app.py",
    ],
)
async def test_everything_else_is_the_plain_404_page(client, path):
    response = await client.get(path)
    assert response.status == 404
    assert response.content_type == "text/html"
    assert await response.text() == NOT_FOUND_PAGE
    assert_secured(response)


async def test_a_wrong_method_is_refused_with_the_headers(client):
    response = await client.post("/healthz")
    assert response.status == 405
    assert_secured(response)


async def test_the_404_page_loads_nothing_from_elsewhere():
    assert "http" not in NOT_FOUND_PAGE.replace('href="/static/style.css"', "")
    assert "<script" not in NOT_FOUND_PAGE
