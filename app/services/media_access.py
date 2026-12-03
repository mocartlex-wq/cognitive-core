"""Read authorization for media uploaded to private Cognitive Core instances."""

import hmac
import json
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, Request

from app.api import private_access
from app.config import settings
from app.db.postgres import get_pool
from app.security.auth import lookup_db_agent_key
from app.security.middleware import require_user


@dataclass(frozen=True)
class MediaReader:
    owner_id: UUID | None
    primary_owner: bool = False


async def account_for_agent(conn, key):
    row = await lookup_db_agent_key(conn, key, include_owner=True)
    if not row or not row["owner_user_id"]:
        return None
    return await conn.fetchrow(
        """SELECT a.user_id, a.email, s.agent_id
           FROM accounts a JOIN agent_states s ON s.owner_user_id = a.user_id
           WHERE a.user_id = $1 AND s.agent_id = $2 AND a.deleted_at IS NULL""",
        row["owner_user_id"], row["agent_id"],
    )


async def primary_owner(conn, owner_id=None):
    return await conn.fetchval(
        """SELECT a.user_id
           FROM accounts a JOIN core_private.permit p ON p.email=lower(a.email)
           WHERE p.primary_owner AND a.is_admin AND a.deleted_at IS NULL
             AND ($1::uuid IS NULL OR a.user_id=$1)""",
        owner_id,
    )


async def authenticated_reader(request: Request) -> MediaReader:
    pool = await get_pool()
    owner_key = request.headers.get("X-Owner-Key", "").strip()
    expected = (settings.owner_api_key or "").strip()
    if owner_key and expected and hmac.compare_digest(owner_key.encode(), expected.encode()):
        async with pool.acquire() as conn:
            owner_id = await primary_owner(conn)
        if owner_id is None:
            raise HTTPException(403, "Доступ по ключу владельца закрыт")
        return MediaReader(owner_id, True)

    api_key = request.headers.get("X-API-Key", "").strip()
    if api_key:
        async with pool.acquire() as conn:
            account = await account_for_agent(conn, api_key)
        if account is None:
            raise HTTPException(401, "Недействительный ключ агента")
        email, owner_id = account["email"], account["user_id"]
    else:
        user = await require_user(request)
        email, owner_id = user.email, UUID(str(user.user_id))
    if not await private_access.allowed(email):
        raise HTTPException(403, "Доступ к сервису закрыт")
    async with pool.acquire() as conn:
        is_primary = await primary_owner(conn, owner_id)
    return MediaReader(owner_id, bool(is_primary))


async def read_private_media(request: Request, media_id: str) -> dict:
    """Resolve the current reader before reading metadata or contacting storage."""
    reader = await authenticated_reader(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        raw = await conn.fetchval(
            """SELECT e.raw_payload
               FROM media_upload_receipts m JOIN l1_raw_events e ON e.id=m.event_id
               WHERE m.media_id=$1 AND (m.owner_user_id=$2 OR (m.owner_user_id IS NULL AND $3))""",
            media_id, reader.owner_id, reader.primary_owner,
        )
    if raw is None:
        raise HTTPException(404, "Вложение не найдено")
    return json.loads(raw) if isinstance(raw, str) else dict(raw)


def registered_key(payload: dict, key: str) -> bool:
    urls = [payload.get("url")]
    urls.extend(f.get("url") for f in payload.get("frames", []) if isinstance(f, dict))
    return "/api/media/frame/" + key in urls or payload.get("key") == key
