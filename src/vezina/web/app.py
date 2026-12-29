"""The bet page's aiohttp application: routes and the headers its responses
carry. Building it opens nothing: cogs.web runs it on [web] host:port.
The link paths (/<token> and its API) are vezina.web.api's."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web
from aiohttp.typedefs import Handler

from vezina.web.api import MAX_BODY, BetApi

if TYPE_CHECKING:
    from vezina.bot import Vezina

STATIC_DIR = Path(__file__).parent / "static"

# the link paths' handlers and rate limits
API: web.AppKey[BetApi] = web.AppKey("api")

# Only this site's own files, never in a frame, no <base> or form posts elsewhere;
# no sniffing a type the response doesn't declare; links out send no Referer
# (a bet link is a secret: it must not leak to another site)
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
# a static file is revalidated (it changes when the bot is updated); anything
# else (a member's bet, prices) is never stored by the browser or a proxy
STATIC_CACHE = "no-cache"
DYNAMIC_CACHE = "no-store"

NOT_FOUND_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Not found</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>
<main>
<h1>Not found</h1>
<p>There is no page at this address.</p>
</main>
</body>
</html>
"""


async def healthz(request: web.Request) -> web.Response:
    """For the reverse proxy and checks: the bot is serving the page."""
    return web.Response(text="ok")


@web.middleware
async def not_found_page(request: web.Request, handler: Handler) -> web.StreamResponse:
    """Every unknown address (a missing static file too) gets the same plain
    404 page: a page never tells whether something was there."""
    try:
        return await handler(request)
    except web.HTTPNotFound:
        return web.Response(status=404, text=NOT_FOUND_PAGE, content_type="text/html")


async def add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """SECURITY_HEADERS, Cache-Control and a blank Server (no aiohttp or
    Python version) on every response the application makes. A response hook
    rather than a middleware: it also covers the ones aiohttp makes for a
    route (405, 500). A request aiohttp can't parse gets its bare 400 before
    any application, without them."""
    response.headers.update(SECURITY_HEADERS)
    response.headers["Server"] = ""
    static = isinstance(response, web.FileResponse)
    response.headers["Cache-Control"] = STATIC_CACHE if static else DYNAMIC_CACHE


def static_file(path: Path) -> Handler:
    async def serve(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(path)

    return serve


def add_static_files(app: web.Application) -> None:
    """A route for each file in STATIC_DIR, under /static/: only those files
    exist (no path from the request ever reaches the file system), and any
    other address gets the 404 page. (aiohttp's add_static answers a missing
    file with an empty 404 of its own.)"""
    for path in sorted(STATIC_DIR.rglob("*")):
        if path.is_file():
            name = path.relative_to(STATIC_DIR).as_posix()
            app.router.add_get(f"/static/{name}", static_file(path))


def make_app(bot: Vezina) -> web.Application:
    """The bet page's application for `bot`; request bodies up to MAX_BODY
    bytes."""
    app = web.Application(middlewares=[not_found_page], client_max_size=MAX_BODY)
    app[API] = BetApi(bot)
    app.on_response_prepare.append(add_security_headers)
    app.router.add_get("/healthz", healthz)
    add_static_files(app)
    app[API].add_routes(app)  # last: /<token> takes any one segment
    return app
