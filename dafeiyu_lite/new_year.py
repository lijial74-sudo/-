"""Per-visitor, per-browser one-time 2027 New Year invitation."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
SEEN_COOKIE = "dfy_new_year_2027_seen"
SEEN_COOKIE_VALUE = "1"
SEEN_COOKIE_MAX_AGE = 365 * 24 * 60 * 60
SOUNDTRACK_FILENAME = "new_year_2027.mp3"


def eligible(now: datetime | None = None) -> bool:
    """Return True iff the current (or supplied) instant falls in calendar year 2027 in Asia/Shanghai."""
    if now is None:
        dt = datetime.now(SHANGHAI_TZ)
    elif now.tzinfo is None:
        dt = now.replace(tzinfo=SHANGHAI_TZ)
    else:
        dt = now.astimezone(SHANGHAI_TZ)
    return dt.year == 2027


def has_seen_cookie(request: web.Request | None) -> bool:
    """Return True iff the requesting browser already carries the 2027 seen cookie."""
    return bool(request is not None and request.cookies.get(SEEN_COOKIE) == SEEN_COOKIE_VALUE)


def pending(request: web.Request | None = None, now: datetime | None = None) -> bool:
    """Return True iff 2027 is active in Asia/Shanghai and this browser has not yet claimed the invitation."""
    return eligible(now) and not has_seen_cookie(request)


def _is_secure_request(request: web.Request) -> bool:
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",", 1)[0].strip().lower()
    return bool(
        request.secure
        or request.headers.get("X-Dafeiyu-Public") == "1"
        or forwarded_proto == "https"
    )


def register(app: web.Application, assets: Path) -> None:
    """Register the per-visitor New Year claim and soundtrack endpoints on the WebUI aiohttp app."""

    async def take(request: web.Request) -> web.Response:
        if request.headers.get("X-New-Year") != "2027":
            raise web.HTTPBadRequest(text="invalid header")
        claimed = pending(request)
        response = web.json_response(
            {"claimed": claimed},
            headers={"Cache-Control": "no-store", "Vary": "Cookie"},
        )
        if claimed:
            response.set_cookie(
                SEEN_COOKIE,
                SEEN_COOKIE_VALUE,
                max_age=SEEN_COOKIE_MAX_AGE,
                path="/",
                httponly=True,
                samesite="Lax",
                secure=_is_secure_request(request),
            )
        return response

    async def soundtrack(_request: web.Request) -> web.StreamResponse:
        audio = assets / SOUNDTRACK_FILENAME
        if not audio.is_file():
            raise web.HTTPNotFound(text="new year soundtrack not found")
        return web.FileResponse(
            audio,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    app.router.add_post("/api/new-year/claim", take)
    app.router.add_get("/api/new-year/music", soundtrack)
