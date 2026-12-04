"""Transport for rooms whose participants are bound to particular clients."""

import hashlib
import hmac
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api import private_access
from app.db.postgres import get_pool
from app.security.auth import lookup_db_agent_key

router = APIRouter(prefix="/room-delivery", tags=["rooms"])
ROOM_MODE = "bound_routes"
PLATFORM = "bound-room-listener"


class DeliveryReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delivery_id: UUID
    text: str = Field(min_length=1, max_length=12000)


async def _transport_identity(pool, request):
    key = request.headers.get("x-api-key")
    token = request.headers.get("x-route-token")
    if not key or len(key) > 512 or not token or len(token) > 512:
        raise HTTPException(401, "Требуются ключ транспорта и подтверждение маршрута")
    async with pool.acquire() as conn:
        identity = await lookup_db_agent_key(conn, key, include_owner=True)
        if not identity or not identity["owner_user_id"]:
            raise HTTPException(401, "Недействительный ключ транспорта")
        email = await conn.fetchval(
            "SELECT email FROM accounts WHERE user_id = $1 AND deleted_at IS NULL",
            identity["owner_user_id"],
        )
    if not email or not await private_access.allowed(email):
        raise HTTPException(403, "Доступ к маршруту закрыт")
    return identity, hashlib.sha256(token.encode()).hexdigest()


async def _authorize_route(conn, room_id, route_id, identity, digest):
    row = await conn.fetchrow(
        """
        SELECT b.token_sha256 FROM room_bound_routes b
          JOIN rooms r ON r.id = b.room_id
          JOIN room_participants p ON p.room_id = b.room_id AND p.agent_id = b.route_id
         WHERE b.room_id = $1 AND b.route_id = $2 AND b.transport_agent_id = $3
           AND r.owner_user_id = $4 AND r.room_mode = $5 AND r.status = 'active' AND NOT r.is_public
         FOR UPDATE OF b
        """,
        room_id, route_id, identity["agent_id"], identity["owner_user_id"], ROOM_MODE,
    )
    if not row or not hmac.compare_digest(row["token_sha256"], digest):
        raise HTTPException(404, "Маршрут не найден")


@router.post("/{room_id}/{route_id}/claim")
async def claim_room_delivery(room_id: UUID, route_id: str, request: Request, response: Response):
    pool = await get_pool()
    identity, digest = await _transport_identity(pool, request)
    async with pool.acquire() as conn, conn.transaction():
        await _authorize_route(conn, room_id, route_id, identity, digest)
        active_until = await conn.fetchval(
            """
            UPDATE room_participants SET last_seen_at = now()
             WHERE room_id = $1 AND agent_id = $2
            RETURNING last_seen_at + interval '180 seconds'
            """,
            room_id, route_id,
        )
        delivery = await conn.fetchrow(
            """
            WITH next_delivery AS (
                SELECT d.delivery_id, m.text
                  FROM room_bound_deliveries d
                  JOIN room_messages m ON m.id = d.delivery_id AND m.room_id = d.room_id
                 WHERE d.room_id = $1 AND d.route_id = $2 AND d.reply_message_id IS NULL
                   AND ((d.claimed_at IS NULL AND d.created_at > now() - interval '24 hours')
                        OR d.claimed_at > now() - interval '10 minutes')
                 ORDER BY d.claimed_at NULLS LAST, d.created_at, d.delivery_id LIMIT 1
            )
            UPDATE room_bound_deliveries d SET claimed_at = COALESCE(d.claimed_at, now())
              FROM next_delivery n
             WHERE d.delivery_id = n.delivery_id
            RETURNING d.delivery_id, d.delivery_id AS parent_id, n.text, d.created_at, d.claimed_at,
                      d.claimed_at + interval '10 minutes' AS expires_at
            """,
            room_id, route_id,
        )
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True, "active_until": active_until, "delivery": dict(delivery) if delivery else None}


@router.post("/{room_id}/{route_id}/reply")
async def reply_to_room_delivery(room_id: UUID, route_id: str, body: DeliveryReply, request: Request):
    pool = await get_pool()
    identity, digest = await _transport_identity(pool, request)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Ответ пуст")
    async with pool.acquire() as conn, conn.transaction():
        await _authorize_route(conn, room_id, route_id, identity, digest)
        delivery = await conn.fetchrow(
            """
            SELECT d.claimed_at, d.reply_message_id, m.text AS reply_text
              FROM room_bound_deliveries d
              JOIN room_messages source ON source.id = d.delivery_id AND source.room_id = d.room_id
              LEFT JOIN room_messages m ON m.id = d.reply_message_id AND m.room_id = d.room_id
             WHERE d.delivery_id = $1 AND d.room_id = $2 AND d.route_id = $3
             FOR UPDATE OF d
            """,
            body.delivery_id, room_id, route_id,
        )
        if delivery is None:
            raise HTTPException(404, "Доставка не найдена")
        if delivery["claimed_at"] is None:
            raise HTTPException(409, "Сначала получите доставку")
        if delivery["reply_message_id"] is not None:
            if delivery["reply_text"] != text:
                raise HTTPException(409, "По этой доставке уже сохранён другой ответ")
            message_id = delivery["reply_message_id"]
        else:
            message_id = await conn.fetchval(
                """
                INSERT INTO room_messages (room_id, from_agent, text, msg_type, parent_id, metadata)
                VALUES ($1, $2, $3, 'message', $4, '{"origin":"live"}')
                RETURNING id
                """,
                room_id, route_id, text, body.delivery_id,
            )
            await conn.execute(
                "UPDATE room_bound_deliveries SET reply_message_id = $1 WHERE delivery_id = $2",
                message_id, body.delivery_id,
            )
    return {"ok": True, "message_id": message_id, "parent_id": body.delivery_id}
