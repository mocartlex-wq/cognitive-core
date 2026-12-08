"""Serve a weekly report only to the existing primary owner's browser session."""

import hashlib

from asyncpg import UndefinedTableError
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from app.db.postgres import get_pool
from app.security.session import SESSION_COOKIE_NAME, verify_session
from app.services.weekly_report import active_revision, private_owner, render_report

router = APIRouter()

_PRIVATE = {
    "Cache-Control": "private, no-store, max-age=0",
    "Vary": "Cookie",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


async def owner_session(request: Request):
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if not cookie:
        return None
    return await verify_session(cookie)


async def can_open_weekly(request: Request) -> bool:
    if not request.cookies.get(SESSION_COOKIE_NAME):
        return False
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        session = await owner_session(request)
        if session is None:
            return False
        user_id = session.user_id
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await private_owner(conn)
    return owner is not None and str(owner) == str(user_id)


@router.get("/weekly", include_in_schema=False)
async def weekly(request: Request):
    # Navigations are never placed in the site's service-worker resource cache.
    # Also refuse fetch and iframe requests from already-installed old workers.
    if (request.headers.get("sec-fetch-mode", "navigate") != "navigate"
            or request.headers.get("sec-fetch-dest", "document") != "document"):
        return PlainTextResponse("Страница недоступна.", 404, headers=_PRIVATE)
    session = await owner_session(request)
    if session is None:
        return RedirectResponse("/ui/login?return=/weekly", 303, headers=_PRIVATE)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await private_owner(conn)
        if owner is None or str(owner) != session.user_id:
            return PlainTextResponse("Страница недоступна.", 404, headers=_PRIVATE)
        try:
            report = await active_revision(conn, owner, content=True)
        except UndefinedTableError:
            report = None
    if report is None:
        return PlainTextResponse("Недельный обзор ещё не опубликован.", 404, headers=_PRIVATE)

    document = report["document"]
    try:
        if hashlib.sha256(document).hexdigest() != report["sha256"]:
            raise ValueError("stored revision checksum mismatch")
        page, policy = render_report(document)
    except ValueError:
        return PlainTextResponse("Недельный обзор временно недоступен.", 503, headers=_PRIVATE)
    return Response(
        page,
        media_type="text/html; charset=utf-8",
        headers={
            **_PRIVATE,
            "Content-Security-Policy": policy,
            "Cross-Origin-Opener-Policy": "same-origin",
            "X-Weekly-Report-SHA256": report["sha256"],
        },
    )
