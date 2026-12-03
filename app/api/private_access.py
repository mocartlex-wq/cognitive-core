"""Opt-in private installation. PostgreSQL enforces the invite list across workers."""
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, EmailStr, StrictBool

from app.db.postgres import get_pool
from app.security.key_hash import compute_key_hmac, is_key_hashing_enabled
from app.security.middleware import require_user

router = APIRouter(prefix="/user/private-access")


def enabled():
    return os.environ.get("COGCORE_PRIVATE_MODE") == "1"


async def page_filter(request, call_next):
    # Leave /health and the empty /chat login shell available to deployment
    # checks. Data and agent endpoints use their respective authentication.
    if enabled():
        path = request.url.path.rstrip("/")
        if path.startswith("/demo") or path == "/static/pricing.html":
            return JSONResponse({"detail": "Сервис работает по приглашениям"}, status_code=403)
        if path in ("", "/sandbox", "/ui/pricing", "/ui/welcome", "/ui/connect") or (
            path.startswith("/static/") and path.endswith(".html")
        ):
            try:
                await require_user(request)
            except HTTPException:
                target = "/ui/pricing" if path == "/ui/pricing" else "/chat"
                return RedirectResponse("/ui/login?return=" + target, status_code=303,
                                        headers={"Cache-Control": "no-store"})
    return await call_next(request)


async def allowed(email):
    if not enabled():
        return True
    pool = await get_pool()
    return await pool.fetchval(
        "SELECT EXISTS(SELECT 1 FROM core_private.permit WHERE email=lower($1))", email
    )


async def owner_only(request):
    if not enabled():
        raise HTTPException(404)
    user = await require_user(request)
    if not user.is_admin:
        raise HTTPException(403)
    pool = await get_pool()
    if not await pool.fetchval(
        """SELECT EXISTS(SELECT 1 FROM core_private.permit p
           JOIN accounts a ON lower(a.email)=p.email WHERE p.primary_owner
           AND a.is_admin AND a.deleted_at IS NULL AND a.user_id::text=$1)""",
        str(user.user_id),
    ):
        raise HTTPException(403)
    return pool


class Change(BaseModel):
    email: EmailStr
    permit: StrictBool


@router.get("/legacy", include_in_schema=False)
async def legacy_access(request: Request):
    """Nginx auth_request for host services without account-level authentication."""
    if not enabled():
        return Response(status_code=204)
    key = request.headers.get("x-api-key")
    if key:
        pool = await get_pool()
        digest = compute_key_hmac(key) if is_key_hashing_enabled() else None
        valid = await pool.fetchval(
            """SELECT EXISTS(SELECT 1 FROM agent_keys k JOIN accounts a ON a.user_id=k.owner_user_id
               JOIN core_private.permit p ON p.email=lower(a.email)
               WHERE p.primary_owner AND a.is_admin AND a.deleted_at IS NULL
               AND k.revoked_at IS NULL AND (k.api_key=$1 OR k.api_key_hmac=$2))""", key, digest
        )
        if not valid:
            raise HTTPException(403)
    else:
        await owner_only(request)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.get("")
async def current_access(request: Request):
    pool = await owner_only(request)
    rows = await pool.fetch(
        """SELECT email,primary_owner FROM core_private.permit
           ORDER BY primary_owner DESC,email"""
    )
    return JSONResponse([dict(row) for row in rows], headers={"Cache-Control": "no-store"})


@router.post("")
async def change_access(body: Change, request: Request):
    if (request.headers.get("origin") != "https://" + request.headers.get("host", "")
            or request.headers.get("x-private-access") != "edit"):
        raise HTTPException(403)
    pool = await owner_only(request)
    mail = str(body.email).lower()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout='4s'")
            # Wait for any concurrent issuance to finish before revoking access.
            await conn.execute(
                "LOCK TABLE accounts,sessions,agent_keys,user_tokens,email_verification_tokens,rooms "
                "IN SHARE ROW EXCLUSIVE MODE"
            )
            primary = await conn.fetchval(
                "SELECT primary_owner FROM core_private.permit WHERE email=$1", mail
            )
            if primary is True:
                raise HTTPException(403)
            if body.permit:
                await conn.execute(
                    "INSERT INTO core_private.permit(email) VALUES ($1) ON CONFLICT DO NOTHING", mail
                )
            elif primary is False:
                await conn.execute("SELECT core_private.withdraw($1)", mail)
    return {"ok": True}
