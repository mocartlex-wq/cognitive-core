"""Endpoints для работы с собственным аккаунтом и его ресурсами.

  GET    /user/me               — текущий профиль (id, email, display_name, is_admin)
  PATCH  /user/me               — обновить display_name / avatar_url
  GET    /user/rooms            — мои комнаты (где я владелец или участник)
  GET    /user/agents           — мои помощники
  POST   /user/agents/create    — создать нового помощника (привязать к этому user)
  DELETE /user/account          — soft-delete аккаунта (30-дневная отсрочка)

Все требуют валидную сессию через require_user.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.api.room_delivery import ROOM_MODE
from app.db.postgres import get_pool
from app.security.middleware import require_user

logger = logging.getLogger(__name__)
def standin_view(participant: dict) -> dict:
    """Что на самом деле означают два переключателя заместителя.

    Их два, они в разных таблицах, и до 17.08 ни один экран не показывал оба
    сразу. 16.08 из-за этого сняли `agent_states.standin_enabled`, а
    `room_participants.auto_respond` остался — и часть реплик агента
    продолжил писать DeepSeek.

    Приоритет здесь не косметический, он повторяет решение демона: при
    включённом полном заместителе `auto_respond` не читается вовсе
    (`cognitive-agent-runtime.py:1852`). Покажи мы «room», когда включён
    глобальный, — оператор снял бы комнатный тумблер и решил, что дело
    сделано, а демон продолжил бы отвечать. Ровно эта последовательность
    и произошла.

    Вынесено отдельной функцией, чтобы проверялось поведение, а не текст
    запроса: тест, повторяющий логику у себя, проверяет свою копию.
    """
    global_on = bool(participant.get("standin_enabled"))
    room_on = bool(participant.get("auto_respond"))
    return {
        "answers_when_offline": global_on or room_on,
        "standin_scope": "global" if global_on else ("room" if room_on else None),
    }


router = APIRouter(prefix="/user", tags=["user"])


# ─────────────────────────────────────────────────────────────────────────
# /user/me
# ─────────────────────────────────────────────────────────────────────────
@router.get("/me")
async def get_me(request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT user_id::text AS user_id, email, display_name, avatar_url,
                   is_admin, email_verified, created_at, last_login_at
              FROM accounts WHERE user_id = $1::uuid
            """,
            user.user_id,
        )
    if not row:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")
    data = dict(row)
    for k in ("created_at", "last_login_at"):
        v = data.get(k)
        if isinstance(v, datetime):
            data[k] = v.isoformat()
    return data


class UpdateProfileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(None, max_length=80)
    avatar_url: str | None = Field(None, max_length=500)


@router.patch("/me")
async def patch_me(body: UpdateProfileBody, request: Request):
    user = await require_user(request)
    sets: list[str] = []
    args: list[Any] = []
    if body.display_name is not None:
        args.append(body.display_name.strip() or None)
        sets.append(f"display_name = ${len(args)}")
    if body.avatar_url is not None:
        url = body.avatar_url.strip() or None
        if url and not (url.startswith("https://") or url.startswith("http://")):
            raise HTTPException(status_code=400, detail="avatar_url должен начинаться с https://")
        args.append(url)
        sets.append(f"avatar_url = ${len(args)}")
    if not sets:
        return {"ok": True, "updated": 0}

    args.append(user.user_id)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            f"UPDATE accounts SET {', '.join(sets)} WHERE user_id = ${len(args)}::uuid",
            *args,
        )
    return {"ok": True, "updated": len(sets)}


# ─────────────────────────────────────────────────────────────────────────
# /user/rooms — мои комнаты
# ─────────────────────────────────────────────────────────────────────────
@router.get("/rooms")
async def my_rooms(request: Request, archived: bool = False):
    """Список комнат пользователя — где он владелец ИЛИ участник.

    В каждой строке есть last_message ({text, from_agent, created_at} либо
    None): без него список строился N запросами /detail — по одному на
    комнату ради одной строки превью. Порядок — по последней активности.

    Возвращает пустой список если таблицы rooms ещё нет (cognitive-rooms.py
    не задеплоен — в этом случае возвращаем 200 + items=[]).
    """
    user = await require_user(request)
    pool = await get_pool()
    items: list[dict[str, Any]] = []
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch(
                """
                SELECT r.id::text AS id, r.name, r.created_at,
                       (r.owner_user_id = $1::uuid) AS is_owner,
                       COALESCE(r.is_public, TRUE) AS is_public,
                       m.text       AS last_text,
                       m.from_agent AS last_from,
                       m.created_at AS last_at
                  FROM rooms r
                  LEFT JOIN room_personal_archive ax ON ax.room_id = r.id AND ax.user_id = $1::uuid
                  -- LATERAL, а не GROUP BY: нужна не агрегация, а последняя
                  -- строка целиком, и она берётся одним обращением к индексу
                  -- idx_rm_room (room_id, created_at DESC).
                  LEFT JOIN LATERAL (
                        SELECT text, from_agent, created_at
                          FROM room_messages
                         WHERE room_id = r.id
                         ORDER BY created_at DESC
                         LIMIT 1
                  ) m ON TRUE
                 -- EXISTS вместо LEFT JOIN + DISTINCT: DISTINCT здесь нужен был
                 -- только чтобы схлопнуть дубли, которые сам же JOIN и создавал,
                 -- а с LATERAL он бы ещё и склеивал разные последние сообщения.
                 WHERE (ax.room_id IS NOT NULL) = $2
                   AND (r.owner_user_id = $1::uuid
                    OR EXISTS (
                        SELECT 1 FROM room_participants p
                         WHERE p.room_id = r.id
                           AND p.agent_id IN (
                               SELECT agent_id FROM agent_states
                                WHERE owner_user_id = $1::uuid)
                    ))
                 -- По последней активности, а не по дате создания: список нужен
                 -- для того, чтобы найти, где только что ответили.
                 ORDER BY COALESCE(m.created_at, r.created_at) DESC
                 LIMIT 200
                """,
                user.user_id, archived,
            )
            for r in rows:
                d = dict(r)
                if isinstance(d.get("created_at"), datetime):
                    d["created_at"] = d["created_at"].isoformat()
                last_at = d.pop("last_at", None)
                last_text = d.pop("last_text", None)
                last_from = d.pop("last_from", None)
                # Превью списка стоило N запросов /detail (плюс ещё N на поиск
                # первой доступной комнаты). Отдаём его прямо здесь: строка
                # списка не должна тянуть всю карточку комнаты.
                d["last_message"] = None if last_at is None else {
                    "text": (last_text or "")[:200],
                    "from_agent": last_from,
                    "created_at": last_at.isoformat()
                    if isinstance(last_at, datetime) else last_at,
                }
                items.append(d)
        except Exception as e:
            # rooms таблица может ещё не существовать в этой БД
            logger.info("my_rooms_skip user_id=%s err=%s", user.user_id, e)

    return {"count": len(items), "items": items}


# ─────────────────────────────────────────────────────────────────────────
# POST /user/rooms — создать комнату (CRUD из /ui/profile)
# PATCH /user/rooms/{id} — переименовать
# DELETE /user/rooms/{id} — удалить
# Direct DB ops (минуя rooms-service на :9098), потому что rooms таблица
# shared в cognitive_postgres. rooms-service отвечает только за messages
# /post /ask /answer (runtime ops). Для CRUD комнат — backend ходит в БД сам.
# ─────────────────────────────────────────────────────────────────────────
class RoomArchiveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archived: StrictBool


@router.patch("/rooms/{room_id}/archive")
async def archive_my_room(room_id: UUID, body: RoomArchiveBody, request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        visible = await conn.fetchval(
            """
            SELECT 1 FROM rooms r
             WHERE r.id = $1 AND (r.owner_user_id = $2::uuid OR EXISTS (
                 SELECT 1 FROM room_participants p
                 JOIN agent_states a ON a.agent_id = p.agent_id
                  WHERE p.room_id = r.id AND a.owner_user_id = $2::uuid
             )) FOR SHARE
            """,
            room_id, user.user_id,
        )
        if visible is None:
            raise HTTPException(404, "Комната отсутствует в вашем списке")
        if body.archived:
            await conn.execute(
                "INSERT INTO room_personal_archive(user_id, room_id) VALUES ($1::uuid, $2) "
                "ON CONFLICT DO NOTHING",
                user.user_id, room_id,
            )
        else:
            await conn.execute(
                "DELETE FROM room_personal_archive WHERE user_id = $1::uuid AND room_id = $2",
                user.user_id, room_id,
            )
    return {"ok": True, "archived": body.archived}


class CreateRoomBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=1, max_length=120)
    description: str | None = Field(None, max_length=500)
    is_public: bool = Field(True)


class PatchRoomBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, min_length=1, max_length=120)
    description: str | None = Field(None, max_length=500)
    is_public: bool | None = None


@router.post("/rooms")
async def create_my_room(body: CreateRoomBody, request: Request):
    """Создать новую комнату — owner становится her owner_user_id.

    Возвращает {id, api_key, name} — api_key (rk_...) можно использовать
    как X-Room-Key чтобы агенты могли join'ниться. UI показывает его в
    диалоге «Поделиться ссылкой».
    """
    user = await require_user(request)
    api_key = "rk_" + secrets.token_urlsafe(32)
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            row = await conn.fetchrow(
                """
                INSERT INTO rooms (name, description, created_by, api_key,
                                   owner_user_id, is_public, status)
                VALUES ($1, $2, $3, $4, $5::uuid, $6, 'active')
                RETURNING id::text AS id, name, api_key, created_at::text
                """,
                body.name, body.description or "", user.email,
                api_key, str(user.user_id), body.is_public,
            )
        except Exception as e:
            logger.error("create_room failed user=%s err=%s", user.user_id, e)
            raise HTTPException(status_code=500, detail=f"Не удалось создать комнату: {e}")
    logger.info("room_created user=%s room=%s name=%s", user.user_id, row["id"], body.name)
    return {
        "id": row["id"],
        "name": row["name"],
        "api_key": row["api_key"],
        "created_at": row["created_at"],
    }


@router.patch("/rooms/{room_id}")
async def patch_my_room(room_id: str, body: PatchRoomBody, request: Request):
    """Переименовать / отредактировать описание / переключить public-флаг.

    Только owner_user_id комнаты может. Возвращает обновлённую запись.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid",
            room_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")

        sets, vals = [], []
        if body.name is not None:
            sets.append(f"name = ${len(vals)+1}")
            vals.append(body.name)
        if body.description is not None:
            sets.append(f"description = ${len(vals)+1}")
            vals.append(body.description)
        if body.is_public:
            mode = await conn.fetchval("SELECT room_mode FROM rooms WHERE id = $1::uuid", room_id)
            if mode == ROOM_MODE:
                raise HTTPException(409, "Комната с привязками остаётся закрытой")
        if body.is_public is not None:
            sets.append(f"is_public = ${len(vals)+1}")
            vals.append(body.is_public)
        if not sets:
            return {"ok": True, "changed": 0}
        vals.append(room_id)
        await conn.execute(
            f"UPDATE rooms SET {', '.join(sets)} WHERE id = ${len(vals)}::uuid",
            *vals,
        )
    logger.info("room_patched user=%s room=%s fields=%s", user.user_id, room_id, len(sets))
    return {"ok": True, "room_id": room_id}


@router.delete("/rooms/{room_id}")
async def delete_my_room(room_id: str, request: Request):
    """Удалить комнату — CASCADE снимает room_participants + room_messages.

    Только owner_user_id может. Возвращает {ok, deleted_messages_count}.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid",
            room_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")
        mode = await conn.fetchval("SELECT room_mode FROM rooms WHERE id = $1::uuid", room_id)
        if mode == ROOM_MODE:
            raise HTTPException(409, "Для комнаты с привязками доступен личный архив")
        # Считаем сообщения для audit (показываем сколько было удалено)
        try:
            msgs = await conn.fetchval(
                "SELECT COUNT(*) FROM room_messages WHERE room_id = $1::uuid",
                room_id,
            ) or 0
        except Exception:
            msgs = 0
        # Удаляем (если CASCADE отсутствует — сначала зависимости)
        try:
            await conn.execute("DELETE FROM room_personal_archive WHERE room_id = $1::uuid", room_id)
            await conn.execute("DELETE FROM room_messages WHERE room_id = $1::uuid", room_id)
            await conn.execute("DELETE FROM room_participants WHERE room_id = $1::uuid", room_id)
            await conn.execute("DELETE FROM rooms WHERE id = $1::uuid", room_id)
        except Exception as e:
            logger.error("delete_room failed user=%s room=%s err=%s", user.user_id, room_id, e)
            raise HTTPException(status_code=500, detail=f"Не удалось удалить: {e}")
    logger.info("room_deleted user=%s room=%s msgs_cleaned=%s", user.user_id, room_id, msgs)
    return {"ok": True, "room_id": room_id, "deleted_messages_count": msgs}


# ─────────────────────────────────────────────────────────────────────────
# GET  /user/rooms/{room_id}/detail — owner-view одной комнаты (M3 UI)
# POST /user/rooms/{room_id}/post   — написать в комнату от своего имени
#
# Owner видит свою комнату через SESSION (require_user) — НЕ через X-Room-Key.
# Owner не внешний агент: room-key нужен только агентам для room_join.
# Direct DB (минуя rooms-service :9098) — rooms/* таблицы shared в
# cognitive_postgres, как и остальной room-CRUD выше.
# Вставлять ПОСЛЕ delete_my_room (перед блоком /user/agents).
# ─────────────────────────────────────────────────────────────────────────
class PostRoomMessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(..., min_length=1, max_length=4000)
    target_agent_id: str | None = Field(default=None, min_length=1, max_length=200)
    client_message_id: UUID | None = None


@router.get("/rooms/{room_id}/detail")
async def get_my_room_detail(room_id: str, request: Request):
    """Полная карточка комнаты для owner-view (/ui/room?id=...).

    Возвращает api_key (для приглашения агентов), список участников и
    последние 50 сообщений треда. Только owner_user_id комнаты видит детали:
    404 если комнаты нет, 403 если она не принадлежит этому пользователю.

    room_participants / room_messages могут быть пустыми (никто ещё не
    join'нулся / не писал) — в этом случае возвращаем [] не падая.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        room = await conn.fetchrow(
            """
            SELECT id::text AS id, name, api_key,
                   COALESCE(is_public, TRUE) AS is_public,
                   owner_user_id::text AS owner_user_id, created_at,
                   -- Дирижёр («старший») существовал в схеме и в сервисе комнат
                   -- с самого начала, но наружу владельцу не отдавался: назначить
                   -- или хотя бы увидеть его из интерфейса было нельзя.
                   conductor_agent_id, COALESCE(room_mode, 'plain') AS room_mode
              FROM rooms WHERE id = $1::uuid
            """,
            room_id,
        )
        if not room:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(room["owner_user_id"]) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")

        participants: list[dict[str, Any]] = []
        try:
            prows = await conn.fetch(
                """
                SELECT p.agent_id, COALESCE(p.role, 'member') AS role,
                       p.joined_at, p.last_seen_at, p.platform, COALESCE(b.display_name, s.agent_label) AS agent_label,
                       COALESCE(p.auto_respond, false) AS auto_respond,
                       -- Второй переключатель заместителя. Он живёт в другой
                       -- таблице и до сих пор не показывался рядом с первым:
                       -- ни один экран и ни одна ручка не отдавали оба сразу.
                       -- 16.08 из-за этого сняли очевидный, а комнатный
                       -- остался, и часть реплик писал DeepSeek.
                       COALESCE(s.standin_enabled, false) AS standin_enabled,
                       -- Присутствие агента. Берём максимум из двух живых
                       -- отметок: MCP-коннект и heartbeat — агент может быть на
                       -- связи по любой из них. GREATEST в PG игнорирует NULL,
                       -- поэтому одной достаточно, и NULL выходит только когда
                       -- нет ни одной. Окно 300с как в /agents/online (там 120с
                       -- по умолчанию, но для комнаты нужна терпимость к паузе
                       -- между heartbeat'ами, иначе чип мигает).
                       -- ⚠️ last_heartbeat_at имеет DEFAULT NOW(): у агента,
                       -- который ни разу не выходил на связь, отметка равна
                       -- created_at (одна транзакция INSERT). На проде это
                       -- дало шести участникам orchestra один и тот же
                       -- «был(а): 2026-08-10T17:02:43» — момент пересоздания
                       -- комнаты, а не присутствие. Отметка не позже
                       -- created_at → NULL («не выходил на связь»).
                       CASE
                         WHEN b.route_id IS NOT NULL AND p.platform = 'bound-room-listener' THEN p.last_seen_at
                         WHEN GREATEST(s.last_mcp_connect_at, s.last_heartbeat_at) > s.created_at
                         THEN GREATEST(s.last_mcp_connect_at, s.last_heartbeat_at)
                       END AS last_seen,
                       COALESCE(CASE
                         WHEN b.route_id IS NOT NULL AND p.platform = 'bound-room-listener' THEN
                           p.last_seen_at BETWEEN NOW() - INTERVAL '180 seconds' AND NOW()
                         ELSE GREATEST(s.last_mcp_connect_at, s.last_heartbeat_at) > s.created_at
                           AND GREATEST(s.last_mcp_connect_at, s.last_heartbeat_at)
                             > NOW() - INTERVAL '300 seconds'
                       END, false) AS online
                  FROM room_participants p
                  LEFT JOIN agent_states s ON s.agent_id = p.agent_id
                  LEFT JOIN room_bound_routes b ON b.room_id = p.room_id AND b.route_id = p.agent_id
                 WHERE p.room_id = $1::uuid
                 ORDER BY p.joined_at ASC NULLS LAST
                 LIMIT 500
                """,
                room_id,
            )
            for p in prows:
                d = dict(p)
                for k in ("joined_at", "last_seen_at", "last_seen"):
                    if isinstance(d.get(k), datetime):
                        d[k] = d[k].isoformat()
                # display_name: красивое имя (agent_label) если задано, иначе agent_id.
                # Чинит рассогласование «профиль: Растр, комната: dsdsd».
                d["display_name"] = d.get("agent_label") or d.get("agent_id")
                d.update(standin_view(d))
                participants.append(d)
        except Exception as e:
            logger.info("room_detail participants_skip room=%s err=%s", room_id, e)

        messages: list[dict[str, Any]] = []
        message_count = 0
        try:
            message_count = await conn.fetchval(
                "SELECT COUNT(*) FROM room_messages WHERE room_id = $1::uuid",
                room_id,
            ) or 0
            # Берём последние 50 (DESC), затем разворачиваем в хронологию для UI
            mrows = await conn.fetch(
                """
                SELECT m.id::text AS id, m.from_agent, m.text, m.created_at,
                       m.parent_id::text AS parent_id,
                       COALESCE(b.display_name, s.agent_label) AS agent_label,
                       -- Происхождение реплики. Владельческая страница читает
                       -- сообщения ЭТИМ запросом, а не через rooms-сервис —
                       -- поля надо добавлять в обоих местах, иначе пометка
                       -- пишется, отдаётся сервисом и не доезжает до экрана,
                       -- на который смотрит человек.
                       m.metadata,
                       CASE WHEN d.delivery_id IS NOT NULL THEN
                           CASE WHEN d.claimed_at IS NULL THEN 'queued' ELSE 'claimed' END
                       END AS delivery_state,
                       COALESCE(d.claimed_at + INTERVAL '10 minutes',
                                d.created_at + INTERVAL '24 hours') AS delivery_expires_at
                  FROM room_messages m
                  LEFT JOIN agent_states s ON s.agent_id = m.from_agent
                  LEFT JOIN room_bound_routes b ON b.room_id = m.room_id AND b.route_id = m.from_agent
                  LEFT JOIN room_bound_deliveries d ON d.room_id = m.room_id AND d.delivery_id = m.id
                 WHERE m.room_id = $1::uuid
                 ORDER BY m.created_at DESC
                 LIMIT 50
                """,
                room_id,
            )
            for m in reversed(mrows):
                d = dict(m)
                if isinstance(d.get("created_at"), datetime):
                    d["created_at"] = d["created_at"].isoformat()
                # display_name: agent_label если есть; для owner:email оставляем как есть
                # (фронт сам форматирует «Вы (email)»), для агентов — красивое имя.
                fa = d.get("from_agent") or ""
                d["display_name"] = d.get("agent_label") or fa
                meta = d.pop("metadata", None) or {}
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (ValueError, TypeError):
                        meta = {}
                # Пусто = «не помечено», а не «живая сессия».
                d["origin"] = meta.get("origin")
                d["origin_model"] = meta.get("model")
                d["is_owner_message"] = fa.casefold() == f"owner:{user.email}".casefold()
                if d["is_owner_message"] and "target_agent_id" in meta:
                    d["target_agent_id"] = meta["target_agent_id"]
                if not d["is_owner_message"] or d.get("delivery_state") is None:
                    d.pop("delivery_state", None)
                    d.pop("delivery_expires_at", None)
                elif isinstance(d.get("delivery_expires_at"), datetime):
                    d["delivery_expires_at"] = d["delivery_expires_at"].isoformat()
                messages.append(d)
        except Exception as e:
            logger.info("room_detail messages_skip room=%s err=%s", room_id, e)

    # Эфемерный «кто печатает» — ключи typing:{room}:{agent} с TTL (см.
    # POST /agents/typing). Redis сам выкидывает протухшие, тут только SCAN.
    typing: list[str] = []
    try:
        from app.db.redis import get_redis
        r = await get_redis()
        async for key in r.scan_iter(match=f"typing:{room_id}:*", count=50):
            label = await r.get(key)
            if label:
                typing.append(label)
    except Exception as e:
        logger.info("room_detail typing_skip room=%s err=%s", room_id, e)

    created = room["created_at"]
    return {
        "id": room["id"],
        "name": room["name"],
        "api_key": None if room["room_mode"] == ROOM_MODE else room["api_key"],
        "is_public": room["is_public"],
        "created_at": created.isoformat() if isinstance(created, datetime) else created,
        "message_count": message_count,
        "participants": participants,
        "messages": messages,
        "typing": typing,
        "conductor_agent_id": room["conductor_agent_id"],
        "room_mode": room["room_mode"],
    }


class AutoRespondBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


@router.post("/rooms/{room_id}/participants/{agent_id}/auto-respond")
async def set_participant_auto_respond(
    room_id: str, agent_id: str, body: AutoRespondBody, request: Request
):
    """Привязать/отвязать агента к авто-ответам в ЭТОЙ комнате (owner-scoped).

    enabled=true → демон cognitive-agent-runtime будит этого агента на ПРЯМОЕ
    @упоминание в данной комнате и постит ответ обратно (через его wake_channel),
    даже если у агента НЕ включён полный 24/7-дежурный (standin_enabled). Привязка
    ровно per-room — флаг живёт на room_participants. Демон подхватит на следующем
    цикле перезагрузки персон (<= PERSONA_REFRESH_SEC).

    404 если комнаты нет / агент не участник; 403 если комната не ваша.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid", room_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")
        mode = await conn.fetchval("SELECT room_mode FROM rooms WHERE id = $1::uuid", room_id)
        if mode == ROOM_MODE:
            raise HTTPException(409, "Заместители в этой комнате отключены")
        res = await conn.execute(
            "UPDATE room_participants SET auto_respond = $1 "
            "WHERE room_id = $2::uuid AND agent_id = $3",
            body.enabled, room_id, agent_id,
        )
    if res.split()[-1] == "0":  # UPDATE 0 → агент не состоит в этой комнате
        raise HTTPException(status_code=404, detail="Агент не участник этой комнаты")
    logger.info("room_auto_respond user=%s room=%s agent=%s enabled=%s",
                user.user_id, room_id, agent_id, body.enabled)
    return {"ok": True, "room_id": room_id, "agent_id": agent_id,
            "auto_respond": body.enabled}


class ConductorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # None снимает назначение — «старшего нет», комната возвращается в режим plain.
    agent_id: str | None = None


@router.post("/rooms/{room_id}/conductor")
async def set_room_conductor(room_id: str, body: ConductorBody, request: Request):
    """Назначить «старшего» комнаты — дирижёра, или снять назначение.

    В веб-чате это адресат по умолчанию. Явный адресат сообщения имеет приоритет.

    Механизм существовал в схеме и в сервисе комнат с самого начала
    (conductor_agent_id + room_mode), но наружу владельцу не отдавался:
    назначить старшего из интерфейса было нельзя, только запросом к сервису
    комнат с ключом комнаты.

    Пустой agent_id снимает назначение. 404 если комнаты нет или агент не
    участник, 403 если комната не ваша.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid", room_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")

        agent_id = (body.agent_id or "").strip() or None
        if agent_id:
            # Назначать можно только участника: дирижёр, которого нет в комнате,
            # получал бы копии сообщений, не имея возможности ответить.
            is_member = await conn.fetchval(
                "SELECT 1 FROM room_participants WHERE room_id = $1::uuid AND agent_id = $2",
                room_id, agent_id,
            )
            if not is_member:
                raise HTTPException(
                    status_code=404,
                    detail="Агент не участник этой комнаты — сначала добавьте его",
                )

        mode = "conductor_v1" if agent_id else "plain"
        mode = await conn.fetchval(
            "UPDATE rooms SET conductor_agent_id = $1, "
            "room_mode = CASE WHEN room_mode = $4 THEN $4 ELSE $2 END WHERE id = $3::uuid "
            "RETURNING room_mode",
            agent_id, mode, room_id, ROOM_MODE,
        )
    logger.info("room_conductor user=%s room=%s agent=%s mode=%s",
                user.user_id, room_id, agent_id, mode)
    return {"ok": True, "room_id": room_id, "conductor_agent_id": agent_id, "room_mode": mode}


class RoomParticipantRoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["member", "executor", "reviewer"]


@router.patch("/rooms/{room_id}/participants/{agent_id}/role")
async def set_room_participant_role(
    room_id: str, agent_id: str, body: RoomParticipantRoleBody, request: Request
):
    """Назначить рабочую роль участнику собственной комнаты."""
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid", room_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")
        role = await conn.fetchval(
            """
            UPDATE room_participants
               SET role = $3
             WHERE room_id = $1::uuid AND agent_id = $2
               AND agent_id <> 'owner' AND agent_id NOT LIKE 'owner:%'
            RETURNING role
            """,
            room_id, agent_id, body.role,
        )
        if role is None:
            raise HTTPException(status_code=404, detail="Агент не участник этой комнаты")
    return {"ok": True, "agent_id": agent_id, "role": role}


@router.post("/rooms/{room_id}/participants/{agent_id}")
async def add_my_room_participant(room_id: str, agent_id: str, request: Request):
    # Owner добавляет СВОЕГО агента участником комнаты напрямую (без room_join со
    # стороны агента): прямой INSERT в room_participants, как другие /user/rooms.
    # После этого @упоминание агента резолвится и можно включить ему auto_respond.
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval("SELECT owner_user_id::text FROM rooms WHERE id = $1::uuid", room_id)
        if not owner:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")
        mode = await conn.fetchval("SELECT room_mode FROM rooms WHERE id = $1::uuid", room_id)
        if mode == ROOM_MODE:
            raise HTTPException(409, "Состав комнаты задан привязками")
        ag_owner = await conn.fetchval("SELECT owner_user_id::text FROM agent_states WHERE agent_id = $1", agent_id)
        if not ag_owner:
            raise HTTPException(status_code=404, detail="Агент не найден")
        if str(ag_owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Это не ваш агент")
        await conn.execute(
            "INSERT INTO room_participants (room_id, agent_id, platform) "
            "VALUES ($1::uuid, $2, 'owner-added') "
            "ON CONFLICT (room_id, agent_id) DO UPDATE SET last_seen_at = NOW()",
            room_id, agent_id,
        )
    logger.info("room_participant_added user=%s room=%s agent=%s", user.user_id, room_id, agent_id)
    return {"ok": True, "room_id": room_id, "agent_id": agent_id}



# ─────────────────────────────────────────────────────────────────────────
# @mention → agent_inbox bridge для OWNER-постов в комнату.
#
# /user/rooms/{id}/post пишет room_messages НАПРЯМУЮ (см. ниже) и потому минует
# мост, который живёт в rooms-сервисе (scripts/cognitive-rooms.py post_message →
# _bridge_to_inbox). Без этого «@Агент …» от владельца НЕ доходит до суточного
# демона (он поллит только agent_inbox) → агент не отвечает. Зеркалим Case 1 из
# _bridge_to_inbox: резолвим @-упоминания room-scoped и дублируем по одному
# событию agent_inbox на получателя с тем же payload (context.via=room), на
# который завязан reverse-мост демона, постящий ответ обратно в комнату.
# Best-effort: ошибка моста НИКОГДА не ломает сам пост в комнату.
# ─────────────────────────────────────────────────────────────────────────
# Двоеточие и точка обязаны входить в класс: идентификаторы сессий Claude Code
# выглядят как `claude-code:CRM-kadastr`. Без них обращение схлопывалось до
# `claude-code`, не резолвилось и уходило в ветку «безадресное» — дирижёру.
#
# Это ВЛАДЕЛЬЧЕСКИЙ путь: ровно то, что происходит, когда владелец пишет агенту
# из веб-интерфейса. В сервисе комнат и в демоне то же место починено
# 2026-08-10, сюда правку тогда не перенесли — разбор @ живёт в трёх копиях.
_MENTION_RE = re.compile(r"@([\w\-.:]+)", re.UNICODE)

# Хвостовая пунктуация не часть имени: «@dsdsd:», «@analyst.» — обычная речь.
_MENTION_TRIM = ":.-"


async def _resolve_room_mentions(conn, room_id: str, text: str) -> list[str]:
    """Распарсить @-упоминания и резолвить каждое в реальный agent_id.

    Room-scoped first (совпадение по agent_id ИЛИ agent_label участника комнаты,
    регистронезависимо), fallback на глобальный agent_states. Дедуп. Нерезолвимые
    @ — отбрасываются. Зеркало _resolve_mentions_to_agents из cognitive-rooms.py.
    """
    mentions = _MENTION_RE.findall(text or "")
    if not mentions:
        return []
    rows = await conn.fetch(
        """
        SELECT p.agent_id, COALESCE(s.agent_label, '') AS label
          FROM room_participants p
          LEFT JOIN agent_states s ON s.agent_id = p.agent_id
         WHERE p.room_id = $1::uuid
        """,
        room_id,
    )
    by_id: dict[str, str] = {}
    by_label: dict[str, str] = {}
    for r in rows:
        aid = r["agent_id"]
        label = r["label"] or ""
        if aid:
            by_id[aid.lower()] = aid
            if label:
                by_label.setdefault(label.lower(), aid)
    resolved: list[str] = []
    seen: set[str] = set()
    for m in mentions:
        # Кандидаты от длинного к короткому: сперва имя как есть, затем без
        # хвостовой пунктуации. Порядок важен — иначе «@dsdsd:» не найдётся,
        # а «@claude-code:CRM» ошибочно схлопнется до «claude-code».
        candidates = [m]
        trimmed = m.rstrip(_MENTION_TRIM)
        if trimmed and trimmed != m:
            candidates.append(trimmed)

        aid = None
        for cand in candidates:
            key = cand.lower()
            aid = by_id.get(key) or by_label.get(key)
            if aid:
                break
        if not aid:
            for cand in candidates:
                g = await conn.fetchrow(
                    "SELECT agent_id FROM agent_states "
                    "WHERE agent_id = $1 OR lower(agent_label) = lower($1) LIMIT 1",
                    cand,
                )
                if g and g["agent_id"]:
                    aid = g["agent_id"]
                    break
        if aid and aid not in seen:
            seen.add(aid)
            resolved.append(aid)
    return resolved


async def _bridge_owner_mentions_to_inbox(
    conn, room_id: str, from_agent: str, text: str
) -> int:
    """Мост owner-постов в L1 agent_inbox. Возвращает число получателей.

    Case 1: @-адресованное → каждому упомянутому агенту. Case 2: безадресное →
    дирижёру комнаты (conductor_agent_id), если назначен — чтобы owner получил
    ответ и без @. Payload идентичен прямому DM ({from,to,text,context}). context.via=room +
    room_id — то, на что завязан reverse-мост демона (ответ постится в комнату).
    Триггер notify_agent_inbox_after_insert на l1_raw_events сам делает NOTIFY →
    демон просыпается. Best-effort: любая ошибка глотается."""
    try:
        recipients = await _resolve_room_mentions(conn, room_id, text)
        recipients = [a for a in recipients if a != from_agent]  # no self-DM
        if recipients:
            # Case 1: @-адресованное → каждому упомянутому агенту.
            for to_agent in recipients:
                payload = {
                    "from": from_agent,
                    "to": to_agent,
                    "text": text,
                    "context": {"via": "room", "room_id": room_id},
                }
                await conn.execute(
                    "INSERT INTO l1_raw_events (source_agent, domain, raw_payload) "
                    "VALUES ($1, $2, $3::jsonb)",
                    from_agent,
                    "agent_inbox",
                    json.dumps(payload, ensure_ascii=False),
                )
            return len(recipients)
        # Case 2: безадресное (нет резолвимого @) → дирижёру комнаты, если назначен,
        # чтобы owner получил ответ и БЕЗ @. Зеркало Case 2 _bridge_to_inbox в
        # cognitive-rooms.py. Автор тут всегда owner:<email> (не агент) → анти-петля
        # по agent_states не нужна. context.unaddressed=true — пометка для дирижёра.
        conductor = await conn.fetchval(
            "SELECT conductor_agent_id FROM rooms WHERE id = $1::uuid", room_id
        )
        if conductor and conductor != from_agent:
            payload = {
                "from": from_agent,
                "to": conductor,
                "text": text,
                "context": {
                    "via": "room",
                    "room_id": room_id,
                    "unaddressed": True,
                },
            }
            await conn.execute(
                "INSERT INTO l1_raw_events (source_agent, domain, raw_payload) "
                "VALUES ($1, $2, $3::jsonb)",
                from_agent,
                "agent_inbox",
                json.dumps(payload, ensure_ascii=False),
            )
            return 1
        return 0
    except Exception as e:  # noqa: BLE001 — best-effort, не должен ломать пост
        logger.warning("owner mention-bridge failed room=%s err=%s", room_id, e)
        return 0


@router.post("/rooms/{room_id}/post")
async def post_my_room_message(room_id: str, body: PostRoomMessageBody, request: Request):
    """Owner пишет в свою комнату от своего имени (from_agent = owner:email).

    INSERT в room_messages триггерит pg_notify('room_event') → агенты в
    комнате получают сообщение через NATS/SSE как обычное. Только
    owner_user_id комнаты может (404 / 403 как в detail).
    """
    user = await require_user(request)
    from_agent = f"owner:{user.email}"
    pool = await get_pool()
    async with pool.acquire() as conn:
        binding_room = await conn.fetchrow(
            "SELECT owner_user_id::text, room_mode, conductor_agent_id FROM rooms WHERE id = $1::uuid",
            room_id,
        )
        if not binding_room or binding_room["owner_user_id"] is None:
            raise HTTPException(status_code=404, detail="Комната не найдена")
        if binding_room["owner_user_id"] != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваша комната")
        if binding_room["room_mode"] == ROOM_MODE:
            return await _post_owner_message_to_bound_route(conn, room_id, from_agent, body, binding_room)
        if body.client_message_id is not None:
            raise HTTPException(422, "ID отправки доступен для комнаты с привязками")
        if "target_agent_id" in body.model_fields_set:
            return await _post_owner_message_with_target(conn, room_id, from_agent, body)
        try:
            message_id = await conn.fetchval(
                """
                INSERT INTO room_messages (room_id, from_agent, text, msg_type)
                VALUES ($1::uuid, $2, $3, 'message')
                RETURNING id::text
                """,
                room_id, from_agent, body.text,
            )
        except Exception as e:
            logger.error("post_room_message failed user=%s room=%s err=%s",
                         user.user_id, room_id, e)
            raise HTTPException(status_code=500, detail="Не удалось отправить сообщение")
        # Мост @-упоминаний в agent_inbox (внутри того же conn) — будит демона,
        # чтобы агент ответил В КОМНАТЕ. Best-effort, не ломает пост.
        bridged = await _bridge_owner_mentions_to_inbox(
            conn, room_id, from_agent, body.text
        )
    logger.info("room_message_posted user=%s room=%s msg=%s mention_bridged=%s",
                user.user_id, room_id, message_id, bridged)
    return {"ok": True, "message_id": message_id}


async def _post_owner_message_to_bound_route(conn, room_id, author, body, room):
    route_id = body.target_agent_id if "target_agent_id" in body.model_fields_set else room["conductor_agent_id"]
    async with conn.transaction():
        if route_id is not None:
            route = await conn.fetchval(
                """
                SELECT b.route_id FROM room_bound_routes b
                  JOIN room_participants p ON p.room_id = b.room_id AND p.agent_id = b.route_id
                 WHERE b.room_id = $1::uuid AND b.route_id = $2
                 FOR SHARE OF b
                """,
                room_id, route_id,
            )
            if route is None:
                raise HTTPException(404, "Нет такого адресата в комнате")
        message_id = await conn.fetchval(
            """
            INSERT INTO room_messages (id, room_id, from_agent, text, msg_type, metadata)
            VALUES (COALESCE($1::uuid, gen_random_uuid()), $2::uuid, $3, $4, 'message',
                    jsonb_build_object('target_agent_id', $5::text))
            ON CONFLICT (id) DO NOTHING
            RETURNING id::text
            """,
            body.client_message_id, room_id, author, body.text, route_id,
        )
        if message_id is None:
            message_id = await conn.fetchval(
                """
                SELECT id::text FROM room_messages
                 WHERE id = $1 AND room_id = $2::uuid AND from_agent = $3 AND text = $4
                   AND metadata ? 'target_agent_id' AND (metadata->>'target_agent_id') IS NOT DISTINCT FROM $5::text
                """,
                body.client_message_id, room_id, author, body.text, route_id,
            )
            if message_id is None:
                raise HTTPException(409, "ID отправки относится к другой реплике")
        elif route_id:
            await conn.execute(
                "INSERT INTO room_bound_deliveries (delivery_id, room_id, route_id) VALUES ($1::uuid, $2::uuid, $3)",
                message_id, room_id, route_id,
            )
    return {"ok": True, "message_id": message_id, "target_agent_id": route_id,
            "delivery_channel": "bound_route" if route_id else "room"}


async def _post_owner_message_with_target(conn, room_id, from_agent, body):
    """Сохранить сообщение и одну согласованную доставку из композера."""
    agent_id = body.target_agent_id
    async with conn.transaction():
        channel = "room"
        message = body.text
        if agent_id is not None:
            participant = await conn.fetchrow(
                """
                SELECT platform FROM room_participants
                 WHERE room_id = $1::uuid AND agent_id = $2
                   AND agent_id <> 'owner' AND agent_id NOT LIKE 'owner:%'
                 FOR SHARE
                """,
                room_id, agent_id,
            )
            if participant is None:
                raise HTTPException(status_code=404, detail="Адресат больше не в этой комнате")
            # Desktop Codex и Kimi читают ленту. DeepSeek и Qwen могут
            # использовать обработчик комнаты или обычный входящий канал.
            listener = agent_id in {"codex-desktop", "kimi-code"} or (
                agent_id in {"deepseek", "qwen"} and participant["platform"] == "orchestra-listener"
            )
            if listener:
                channel = "room_listener"
            else:
                channel = "inbox"
            # Полный ID перед текстом нужен обработчикам ленты, включая
            # ответы с цитатой. Для inbox имя также видно в истории.
            leading = _MENTION_RE.match(message)
            if not leading or leading[1] != agent_id:
                message = f"@{agent_id} {message}"
        message_id = await conn.fetchval(
            """
            INSERT INTO room_messages (room_id, from_agent, text, msg_type, metadata)
            VALUES ($1::uuid, $2, $3, 'message', jsonb_build_object('target_agent_id', $4::text))
            RETURNING id::text
            """,
            room_id, from_agent, message, agent_id,
        )
        if channel == "inbox":
            payload = {
                "from": from_agent,
                "to": agent_id,
                "text": message,
                "context": {"via": "room", "room_id": room_id, "message_id": message_id},
            }
            await conn.execute(
                "INSERT INTO l1_raw_events (source_agent, domain, raw_payload) "
                "VALUES ($1, $2, $3::jsonb)",
                from_agent, "agent_inbox", json.dumps(payload, ensure_ascii=False),
            )
    return {
        "ok": True, "message_id": message_id, "target_agent_id": agent_id,
        "delivery_channel": channel,
    }


# ─────────────────────────────────────────────────────────────────────────
# /user/agents — мои помощники
# ─────────────────────────────────────────────────────────────────────────
@router.get("/agents")
async def my_agents(request: Request):
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT agent_id, agent_label, current_task, project, machine, capabilities,
                   last_heartbeat_at, total_events, total_checkpoints, updated_at,
                   last_mcp_connect_at, last_mcp_disconnect_at,
                   first_mcp_connect_at,
                   machine_fingerprint, machine_label,
                   status, created_at, standin_enabled, wake_channel, brain_id,
                   -- Presence: MCP-online если connect в последние 60 сек
                   (last_mcp_connect_at IS NOT NULL
                    AND last_mcp_connect_at > NOW() - INTERVAL '60 seconds') AS mcp_online,
                   -- PR #35: pending_claim TTL — секунд до auto-delete
                   GREATEST(0, EXTRACT(EPOCH FROM (created_at + INTERVAL '10 minutes' - NOW()))::int) AS pending_ttl_sec
              FROM agent_states
             WHERE owner_user_id = $1::uuid
             ORDER BY (status = 'pending_claim') DESC,  -- pending наверху
                      machine_fingerprint NULLS LAST,
                      mcp_online DESC,
                      last_heartbeat_at DESC NULLS LAST
            """,
            user.user_id,
        )
    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for k in ("last_heartbeat_at", "updated_at", "last_mcp_connect_at",
                  "last_mcp_disconnect_at", "first_mcp_connect_at", "created_at"):
            v = d.get(k)
            if isinstance(v, datetime):
                d[k] = v.isoformat()
        items.append(d)

    # v3: группируем по machine_fingerprint в отдельной структуре для UI
    # (агенты без fp идут в группу «legacy» — те что без installer-а)
    machines: dict[str, dict[str, Any]] = {}
    for item in items:
        fp = item.get("machine_fingerprint") or "_no_machine"
        if fp not in machines:
            machines[fp] = {
                "machine_fingerprint": item.get("machine_fingerprint"),
                "machine_label": item.get("machine_label") or "Без машины",
                "agents": [],
                "any_online": False,
            }
        machines[fp]["agents"].append(item)
        if item.get("mcp_online"):
            machines[fp]["any_online"] = True

    return {
        "count": len(items),
        "items": items,  # backward compat — flat list
        "machines": list(machines.values()),  # v3 — grouped by machine
    }


class CreateAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(..., min_length=3, max_length=64, pattern=r"^[\w.\-]+$")
    description: str | None = Field(None, max_length=300)
    project: str | None = Field(None, max_length=64)
    machine: str | None = Field(None, max_length=128)
    capabilities: list[str] | None = None
    machine_fingerprint: str | None = Field(None, min_length=8, max_length=32, pattern=r"^[a-f0-9]+$")
    machine_label: str | None = Field(None, max_length=128)


async def _create_agent_core(user, body: CreateAgentBody) -> dict:
    """Реализация регистрации помощника. Reusable из других routers
    (connect.py wizard) — без HTTP-hop, без повторного require_user.

    Параметры:
        user: объект пользователя с .user_id (из require_user / session)
        body: CreateAgentBody уже валидированный

    Returns:
        dict с полями ok, agent_id, api_key, warning.

    Raises:
        HTTPException 409 если agent_id занят.
    """
    import json as _json

    api_key = secrets.token_urlsafe(32)

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Проверка уникальности
        existing = await conn.fetchval(
            "SELECT 1 FROM agent_states WHERE agent_id = $1", body.agent_id,
        )
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"Помощник с id «{body.agent_id}» уже существует. Выберите другой id.",
            )

        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO agent_states
                    (agent_id, owner_user_id, project, machine, capabilities, notes,
                     machine_fingerprint, machine_label)
                VALUES ($1, $2::uuid, $3, $4, $5::jsonb, $6, $7, $8)
                """,
                body.agent_id,
                user.user_id,
                body.project,
                body.machine,
                _json.dumps(body.capabilities or [], ensure_ascii=False),
                body.description,
                body.machine_fingerprint,
                body.machine_label,
            )
            await conn.execute(
                """
                INSERT INTO agent_keys (api_key, agent_id, description, owner_user_id)
                VALUES ($1, $2, $3, $4::uuid)
                """,
                api_key, body.agent_id, body.description, user.user_id,
            )

    # v3+: lifecycle event — owner видит «agent_id зарегистрирован» в списке
    # событий, можно использовать для billing/audit (когда какой agent был создан)
    try:
        import json as _j
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO l1_raw_events (source_agent, domain, raw_payload) VALUES ($1, $2, $3::jsonb)",
                body.agent_id, "agent_lifecycle",
                _j.dumps({
                    "event": "agent_created",
                    "task": "agent зарегистрирован",
                    "project": body.project or "?",
                    "machine": body.machine,
                    "description": body.description,
                }, ensure_ascii=False),
            )
    except Exception:
        pass  # lifecycle event — не критично если упало

    logger.info(
        "agent_created user_id=%s agent_id=%s project=%s",
        user.user_id, body.agent_id, body.project or "?",
    )
    return {
        "ok": True,
        "agent_id": body.agent_id,
        "api_key": api_key,
        "warning": "Сохраните api_key — больше его показать нельзя.",
    }


@router.get("/agents/{agent_id}/events")
async def agent_events(agent_id: str, request: Request, limit: int = 20):
    """Список последних L1-событий конкретного помощника.

    Owner может развернуть card агента → увидеть что он делал. Используется
    для:
    - Audit log (история действий)
    - Billing readiness — счётчик event-ов под подписку/тариф
    - Debug — понять чем агент занят

    Owner-check: проверяем что agent принадлежит user'у.
    """
    user = await require_user(request)
    limit = max(1, min(int(limit), 100))
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM agent_states WHERE agent_id = $1",
            agent_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Помощник не найден")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваш помощник")
        rows = await conn.fetch(
            """
            SELECT id::text AS id, domain, raw_payload, timestamp::text AS timestamp
              FROM l1_raw_events
             WHERE source_agent = $1
             ORDER BY timestamp DESC
             LIMIT $2
            """,
            agent_id, limit,
        )
        items = [dict(r) for r in rows]

        # Synthetic «agent_created» event для legacy агентов без lifecycle-записи.
        # Берётся из agent_states.updated_at (когда впервые зарегистрирован).
        # Cмотрим есть ли уже lifecycle event с domain=agent_lifecycle — если нет,
        # добавляем синтетический в конец списка.
        has_lifecycle = any(
            (i.get("domain") == "agent_lifecycle") for i in items
        )
        if not has_lifecycle:
            meta = await conn.fetchrow(
                """
                SELECT updated_at::text AS created, machine_label, project, notes
                  FROM agent_states WHERE agent_id = $1
                """,
                agent_id,
            )
            if meta:
                items.append({
                    "id": "synthetic-lifecycle",
                    "domain": "agent_lifecycle",
                    "raw_payload": {
                        "event": "agent_registered",
                        "task": "agent зарегистрирован",
                        "project": meta["project"] or "—",
                        "machine": meta["machine_label"] or "—",
                        "description": meta["notes"] or None,
                        "synthetic": True,
                    },
                    "timestamp": meta["created"],
                })

    return {
        "agent_id": agent_id,
        "count": len(items),
        "limit": limit,
        "events": items,
    }


@router.get("/usage")
async def get_usage(request: Request):
    """PR #23 multi-tenant: per-owner usage summary для profile.html карточки.

    Возвращает tier + (events/storage/agents): used/max/pct.
    Если owner_quotas строка не существует — fallback к defaults free-tier.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT tier, max_events_per_day, max_storage_mb, max_agents,
                   max_recall_per_min, events_today, storage_mb_now,
                   agents_count, suspended
              FROM owner_quotas
             WHERE owner_user_id = $1::uuid
            """,
            user.user_id,
        )
    if not row:
        # Триггер ensure_owner_quota должен был создать строку при регистрации,
        # но если миграция 0007 ещё не применилась — возвращаем сырые defaults.
        return {
            "tier": "free",
            "events": {"used": 0, "max": 10000, "pct": 0},
            "storage_mb": {"used": 0, "max": 1024, "pct": 0},
            "agents": {"used": 0, "max": 10, "pct": 0},
            "suspended": False,
            "note": "owner_quotas row не найдена (migration 0007 не применена?)",
        }
    return {
        "tier": row["tier"],
        "events": {
            "used": row["events_today"],
            "max": row["max_events_per_day"],
            "pct": round(100 * row["events_today"] / max(1, row["max_events_per_day"]), 1),
        },
        "storage_mb": {
            "used": round(float(row["storage_mb_now"]), 2),
            "max": row["max_storage_mb"],
            "pct": round(100 * float(row["storage_mb_now"]) / max(1, row["max_storage_mb"]), 1),
        },
        "agents": {
            "used": row["agents_count"],
            "max": row["max_agents"],
            "pct": round(100 * row["agents_count"] / max(1, row["max_agents"]), 1),
        },
        "suspended": bool(row["suspended"]),
    }


class StandinBody(BaseModel):
    enabled: bool


@router.post("/agents/{agent_id}/standin")
async def set_agent_standin(agent_id: str, body: StandinBody, request: Request):
    """Включить/выключить серверного 24/7-дублёра для агента (owner-scoped).

    Когда enabled=true, демон cognitive-agent-runtime отвечает за этого агента,
    пока его основной Claude офлайн (контекстная персона из памяти владельца).
    Меняет только agent_states.standin_enabled. Демон подхватит на следующем
    цикле перезагрузки персон (<= PERSONA_REFRESH_SEC)."""
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE agent_states SET standin_enabled = $1 "
            "WHERE agent_id = $2 AND owner_user_id = $3::uuid",
            body.enabled, agent_id, user.user_id,
        )
    if res.split()[-1] == "0":  # UPDATE 0 → не ваш агент или не существует
        raise HTTPException(status_code=404, detail="Агент не найден")
    logger.info("standin_toggle user=%s agent=%s enabled=%s",
                user.user_id, agent_id, body.enabled)
    return {"ok": True, "agent_id": agent_id, "standin_enabled": body.enabled}


class BrainBody(BaseModel):
    brain_id: str | None = None   # join existing brain by id; null/"" = detach
    name: str | None = None       # create a new brain with this name and join it


@router.post("/agents/{agent_id}/brain")
async def set_agent_brain(agent_id: str, body: BrainBody, request: Request):
    """Привязать устройство к ОБЩЕМУ МОЗГУ (brain) — несколько устройств одного
    владельца действуют как ОДИН логический агент: общее рабочее состояние
    (cognitive_continue/resume), общая история чекпоинтов и общая (owner-scoped)
    память. brain_id → присоединить к существующему; name → создать новый и
    присоединить; пусто → отвязать (стать одиночным)."""
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owns = await conn.fetchval(
            "SELECT 1 FROM agent_states WHERE agent_id=$1 AND owner_user_id=$2::uuid",
            agent_id, user.user_id,
        )
        if not owns:
            raise HTTPException(status_code=404, detail="Агент не найден")
        target = (body.brain_id or "").strip()
        if not target and body.name and body.name.strip():
            import uuid as _uuid
            target = "brain_" + _uuid.uuid4().hex[:12]
            await conn.execute(
                "INSERT INTO brains (brain_id, owner_user_id, name) VALUES ($1,$2::uuid,$3)",
                target, user.user_id, body.name.strip()[:80],
            )
        elif target:
            ok = await conn.fetchval(
                "SELECT 1 FROM brains WHERE brain_id=$1 AND owner_user_id=$2::uuid",
                target, user.user_id,
            )
            if not ok:
                raise HTTPException(status_code=404, detail="Мозг не найден")
        await conn.execute(
            "UPDATE agent_states SET brain_id=$1 WHERE agent_id=$2 AND owner_user_id=$3::uuid",
            (target or None), agent_id, user.user_id,
        )
    logger.info("brain_set user=%s agent=%s brain=%s", user.user_id, agent_id, target or None)
    return {"ok": True, "agent_id": agent_id, "brain_id": (target or None)}


@router.get("/brains")
async def my_brains(request: Request):
    """Список общих мозгов владельца + устройства в каждом."""
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        brains = await conn.fetch(
            "SELECT brain_id, name, created_at FROM brains WHERE owner_user_id=$1::uuid ORDER BY created_at",
            user.user_id,
        )
        members = await conn.fetch(
            "SELECT agent_id, agent_label, machine_label, brain_id FROM agent_states "
            "WHERE owner_user_id=$1::uuid AND brain_id IS NOT NULL",
            user.user_id,
        )
    by_brain: dict[str, list] = {}
    for m in members:
        by_brain.setdefault(m["brain_id"], []).append({
            "agent_id": m["agent_id"],
            "label": m["agent_label"] or m["machine_label"] or m["agent_id"],
        })
    return {"brains": [
        {
            "brain_id": b["brain_id"],
            "name": b["name"],
            "created_at": b["created_at"].isoformat() if b["created_at"] else None,
            "devices": by_brain.get(b["brain_id"], []),
        }
        for b in brains
    ]}


class ChannelBody(BaseModel):
    channel: str  # deepseek | claude_routine | managed | custom_llm
    config: dict[str, Any] | None = None  # routine:{fire_url,token} managed:{api_key} custom_llm:{base_url,api_key,model}


_VALID_CHANNELS = {"deepseek", "claude_routine", "managed", "custom_llm", "webhook"}


def _encrypt_config(d: dict) -> dict:
    """Encrypt per-agent channel config (provider API keys) at rest with Fernet
    (COGCORE_CONFIG_KEY env). Stored as {'_enc': <token>}; the daemon decrypts on
    read. If no key is configured, fall back to plaintext so the feature still
    works (logged) rather than hard-failing."""
    key = os.environ.get("COGCORE_CONFIG_KEY")
    if not key:
        logger.warning("COGCORE_CONFIG_KEY unset — storing channel config UNENCRYPTED")
        return d
    try:
        from cryptography.fernet import Fernet
        token = Fernet(key.encode()).encrypt(json.dumps(d).encode()).decode()
        return {"_enc": token}
    except Exception as e:  # noqa: BLE001
        logger.error("channel config encrypt failed: %s — storing plaintext", e)
        return d


@router.post("/agents/{agent_id}/channel")
async def set_agent_channel(agent_id: str, body: ChannelBody, request: Request):
    """Выбрать способ связи (wake_channel) для агента (owner-scoped) + сохранить
    секретный config (Routine fire_url+token / managed key) в agent_channel_config.

    Секреты НЕ возвращаются в /user/agents — только сам channel. Демон читает
    channel+config и маршрутизирует: deepseek (дублёр) / claude_routine (/fire) /
    managed (фаза 2)."""
    user = await require_user(request)
    if body.channel not in _VALID_CHANNELS:
        raise HTTPException(status_code=400, detail="Неизвестный канал")
    pool = await get_pool()
    async with pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE agent_states SET wake_channel = $1 "
            "WHERE agent_id = $2 AND owner_user_id = $3::uuid",
            body.channel, agent_id, user.user_id,
        )
        if res.split()[-1] == "0":
            raise HTTPException(status_code=404, detail="Агент не найден")
        if body.config is not None:
            await conn.execute(
                "INSERT INTO agent_channel_config (agent_id, config, updated_at) "
                "VALUES ($1, $2::jsonb, NOW()) "
                "ON CONFLICT (agent_id) DO UPDATE SET config = $2::jsonb, updated_at = NOW()",
                agent_id, json.dumps(_encrypt_config(body.config)),
            )
        elif body.channel == "deepseek":
            # Free default needs no secret — drop any stored provider config (hygiene).
            await conn.execute("DELETE FROM agent_channel_config WHERE agent_id = $1", agent_id)
    logger.info("channel_set user=%s agent=%s channel=%s has_config=%s",
                user.user_id, agent_id, body.channel, body.config is not None)
    return {"ok": True, "agent_id": agent_id, "wake_channel": body.channel}


@router.post("/agents/{agent_id}/channel/test")
async def test_agent_channel(agent_id: str, body: ChannelBody, request: Request):
    """Make ONE tiny live call to the provider in `config` (without saving) so the
    owner can verify a channel works before relying on it. Returns {ok, detail}.
    Owner-gated (prevents using this as an open LLM proxy)."""
    await require_user(request)
    import httpx
    ch = body.channel
    cfg = body.config or {}
    try:
        if ch == "deepseek":
            return {"ok": True, "detail": "DeepSeek-дублёр (сервер) — всегда доступен"}
        if ch == "custom_llm":
            base = (cfg.get("base_url") or "").rstrip("/")
            model = cfg.get("model")
            key = cfg.get("api_key") or cfg.get("key")
            if not base or not model:
                raise HTTPException(status_code=400, detail="Нужны base_url и model")
            url = base if base.endswith("/chat/completions") else base + "/chat/completions"
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = f"Bearer {key}"
            payload = {"model": model, "max_tokens": 16,
                       "messages": [{"role": "user", "content": "ping — ответь словом ok"}]}
            async with httpx.AsyncClient(timeout=20) as cli:
                r = await cli.post(url, json=payload, headers=headers)
            if r.status_code != 200:
                return {"ok": False, "detail": f"HTTP {r.status_code}: {r.text[:160]}"}
            d = r.json()
            sample = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "")[:80]
            return {"ok": True, "detail": f"✓ {model} ответил: {sample}".strip()}
        if ch == "managed":
            key = cfg.get("api_key") or cfg.get("key")
            if not key:
                raise HTTPException(status_code=400, detail="Нужен sk-ant ключ")
            model = cfg.get("model", "claude-3-5-sonnet-20241022")
            headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
                       "content-type": "application/json"}
            payload = {"model": model, "max_tokens": 16,
                       "messages": [{"role": "user", "content": "ping — reply ok"}]}
            async with httpx.AsyncClient(timeout=20) as cli:
                r = await cli.post("https://api.anthropic.com/v1/messages", json=payload, headers=headers)
            if r.status_code != 200:
                return {"ok": False, "detail": f"HTTP {r.status_code}: {r.text[:160]}"}
            d = r.json()
            sample = "".join(p.get("text", "") for p in (d.get("content") or []) if isinstance(p, dict))[:80]
            return {"ok": True, "detail": f"✓ Claude ответил: {sample}".strip()}
        if ch == "claude_routine":
            fire = cfg.get("fire_url") or cfg.get("url") or ""
            tok = cfg.get("token") or ""
            ok_fmt = ("/routines/" in fire and fire.endswith("/fire") and tok.startswith("sk-ant"))
            return {"ok": ok_fmt,
                    "detail": ("Формат корректен. Полная проверка — напиши агенту в комнате "
                               "(fire создаёт облачную сессию, поэтому авто-тест её не запускает)."
                               if ok_fmt else "fire_url/token не похожи на Routine API-триггер")}
        if ch == "webhook":
            hook = cfg.get("webhook_url") or cfg.get("url")
            if not hook:
                raise HTTPException(status_code=400, detail="Нужен webhook_url")
            headers = {"Content-Type": "application/json"}
            if cfg.get("secret"):
                headers["X-Wake-Secret"] = cfg["secret"]
            async with httpx.AsyncClient(timeout=15) as cli:
                r = await cli.post(hook, json={"event": "test", "text": "ping от Cognitive Core"}, headers=headers)
            if 200 <= r.status_code < 300:
                return {"ok": True, "detail": f"✓ webhook ответил HTTP {r.status_code}"}
            return {"ok": False, "detail": f"webhook вернул HTTP {r.status_code}: {r.text[:120]}"}
        raise HTTPException(status_code=400, detail="Неизвестный канал")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": f"Ошибка: {type(e).__name__}: {e}"}


@router.post("/agents/create")
async def create_agent(body: CreateAgentBody, request: Request):
    """Зарегистрировать нового помощника и выдать ему API key.

    Помощник сразу привязан к текущему пользователю (owner_user_id).
    Возвращает api_key один раз — после этого его нельзя увидеть снова.

    Тонкий wrapper над _create_agent_core() для reuse из connect.py wizard.
    """
    user = await require_user(request)
    return await _create_agent_core(user, body)


class PatchAgentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_label: str | None = Field(None, max_length=128)
    description: str | None = Field(None, max_length=300)
    project: str | None = Field(None, max_length=64)
    # Per-agent переименование (отображаемое имя помощника, НЕ agent_id).
    agent_label: str | None = Field(None, max_length=128)
    # «Перенос» помощника в другую машину-группу: задаём целевые
    # machine_fingerprint + machine_label именно этому агенту (не broadcast).
    # move_fingerprint="" (пустая строка) → перенести в «Без машины» (NULL).
    move_fingerprint: str | None = Field(None, max_length=32)
    move_label: str | None = Field(None, max_length=128)


@router.patch("/agents/{agent_id}")
async def patch_agent(agent_id: str, body: PatchAgentBody, request: Request):
    """Переименовать машину / помощника / описание, или перенести в др. машину.

    machine_label — общий атрибут группы агентов с одинаковым machine_fingerprint
    (UI карандаш висит на шапке машины). При изменении machine_label
    обновляем ВСЕ строки этого fingerprint у этого owner-а, иначе grouping
    в /agents показывает разный label у разных агентов одной машины (race).
    agent_label / description / project — per-agent, обновляется только этот row.
    move_fingerprint/move_label — «перенос» этого агента в другую машину-группу
    (per-agent, не broadcast). Пустой move_fingerprint → группа «Без машины».
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT owner_user_id::text AS owner, machine_fingerprint "
            "FROM agent_states WHERE agent_id = $1",
            agent_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Помощник не найден")
        if str(row["owner"]) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваш помощник")
        fingerprint = row["machine_fingerprint"]

        rows_changed = 0

        # 0a) agent_label → per-agent (переименование конкретного помощника)
        if body.agent_label is not None:
            res = await conn.execute(
                "UPDATE agent_states SET agent_label = $1, updated_at = NOW() "
                "WHERE agent_id = $2",
                body.agent_label.strip() or None, agent_id,
            )
            try:
                rows_changed += int(res.split()[-1])
            except (ValueError, IndexError):
                pass

        # 0b) перенос в другую машину-группу (per-agent)
        if body.move_fingerprint is not None:
            target_fp = body.move_fingerprint.strip() or None
            if target_fp is not None:
                # валидируем: целевая группа должна принадлежать этому owner-у
                # (нельзя «перенести» в чужой fingerprint). Берём её label если
                # move_label не задан явно.
                tgt = await conn.fetchrow(
                    "SELECT machine_label FROM agent_states "
                    "WHERE owner_user_id = $1 AND machine_fingerprint = $2 LIMIT 1",
                    user.user_id, target_fp,
                )
                target_label = (body.move_label.strip() if body.move_label else None) or (
                    tgt["machine_label"] if tgt else None
                ) or "Машина"
            else:
                target_label = None  # «Без машины»
            res = await conn.execute(
                "UPDATE agent_states "
                "SET machine_fingerprint = $1, machine_label = $2, updated_at = NOW() "
                "WHERE agent_id = $3 AND owner_user_id = $4",
                target_fp, target_label, agent_id, user.user_id,
            )
            try:
                rows_changed += int(res.split()[-1])
            except (ValueError, IndexError):
                pass

        # 1) machine_label → broadcast to entire machine group (если есть fingerprint)
        if body.machine_label is not None:
            if fingerprint:
                res = await conn.execute(
                    "UPDATE agent_states SET machine_label = $1, updated_at = NOW() "
                    "WHERE owner_user_id = $2 AND machine_fingerprint = $3",
                    body.machine_label, user.user_id, fingerprint,
                )
            else:
                # legacy агент без fingerprint — обновляем только его
                res = await conn.execute(
                    "UPDATE agent_states SET machine_label = $1, updated_at = NOW() "
                    "WHERE agent_id = $2",
                    body.machine_label, agent_id,
                )
            try:
                rows_changed += int(res.split()[-1])
            except (ValueError, IndexError):
                pass

        # 2) per-agent fields → только этот row
        per_agent_sets, per_agent_vals = [], []
        if body.description is not None:
            per_agent_sets.append(f"notes = ${len(per_agent_vals)+1}")
            per_agent_vals.append(body.description)
        if body.project is not None:
            per_agent_sets.append(f"project = ${len(per_agent_vals)+1}")
            per_agent_vals.append(body.project)
        if per_agent_sets:
            per_agent_sets.append("updated_at = NOW()")
            per_agent_vals.append(agent_id)
            res = await conn.execute(
                f"UPDATE agent_states SET {', '.join(per_agent_sets)} "
                f"WHERE agent_id = ${len(per_agent_vals)}",
                *per_agent_vals,
            )
            try:
                rows_changed += int(res.split()[-1])
            except (ValueError, IndexError):
                pass

    logger.info(
        "agent_patched user=%s agent=%s fp=%s rows_changed=%s",
        user.user_id, agent_id, fingerprint, rows_changed,
    )
    return {"ok": True, "agent_id": agent_id, "rows_changed": rows_changed}


@router.get("/media")
async def my_media(request: Request, limit: int = 24):
    """Список последних загрузок media владельца (через cogmedia или /ui/admin/media).

    Для admin показываем все L1 события domain=media_analysis (owner-key auth
    не имеет user_id binding, но admin владеет всем). Для не-admin —
    события где source_agent принадлежит этому user_id.
    """
    user = await require_user(request)
    limit = max(1, min(int(limit), 100))
    pool = await get_pool()
    async with pool.acquire() as conn:
        if user.is_admin:
            # Admin видит ВСЕ медиа на сервере
            rows = await conn.fetch(
                """
                SELECT id::text AS id, source_agent, raw_payload, timestamp::text AS timestamp
                  FROM l1_raw_events
                 WHERE domain = 'media_analysis'
                 ORDER BY timestamp DESC
                 LIMIT $1
                """,
                limit,
            )
        else:
            # Non-admin: только своих агентов
            rows = await conn.fetch(
                """
                SELECT e.id::text AS id, e.source_agent, e.raw_payload, e.timestamp::text AS timestamp
                  FROM l1_raw_events e
                  JOIN agent_states ast ON ast.agent_id = e.source_agent
                 WHERE e.domain = 'media_analysis'
                   AND ast.owner_user_id = $1::uuid
                 ORDER BY e.timestamp DESC
                 LIMIT $2
                """,
                user.user_id, limit,
            )
    items = []
    for r in rows:
        d = dict(r)
        payload = d.get("raw_payload")
        if isinstance(payload, str):
            try:
                import json as _j
                payload = _j.loads(payload)
            except Exception:
                payload = {}
        d["raw_payload"] = payload
        # Compact summary fields for UI
        d["media_id"] = payload.get("media_id", "?") if isinstance(payload, dict) else "?"
        d["kind"] = payload.get("kind", "?") if isinstance(payload, dict) else "?"
        d["filename"] = payload.get("filename", "?") if isinstance(payload, dict) else "?"
        d["size_bytes"] = payload.get("size_bytes", 0) if isinstance(payload, dict) else 0
        # Thumbnail URL
        if d["kind"] == "video" and isinstance(payload, dict):
            frames = payload.get("frames", [])
            d["thumbnail"] = frames[0].get("url", "") if frames else ""
        elif d["kind"] == "image" and isinstance(payload, dict):
            d["thumbnail"] = payload.get("url", "")
        else:
            d["thumbnail"] = ""  # audio has no thumb
        d["transcript"] = (payload.get("transcript") or "") if isinstance(payload, dict) else ""
        # TTL: 15 мин с момента upload. После — MinIO файлы удалены, metadata
        # остаётся. UI показывает chip «удалён» вместо thumbnail.
        d["cleaned_up"] = bool(payload.get("cleaned_up")) if isinstance(payload, dict) else False
        items.append(d)
    return {"count": len(items), "items": items, "ttl_minutes": 15}


@router.delete("/agents/{agent_id}")
async def delete_agent(agent_id: str, request: Request):
    """Удалить помощника: revoke все api_keys + удалить agent_states.

    Hard delete — записи L1/L2 от этого agent_id остаются (история не теряется),
    но agent больше не может писать новые события (key revoked).
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        owner = await conn.fetchval(
            "SELECT owner_user_id::text FROM agent_states WHERE agent_id = $1",
            agent_id,
        )
        if not owner:
            raise HTTPException(status_code=404, detail="Помощник не найден")
        if str(owner) != str(user.user_id):
            raise HTTPException(status_code=403, detail="Не ваш помощник")
        async with conn.transaction():
            # Revoke all api_keys (soft revoke — last_used_at + revoked_at = NOW)
            await conn.execute(
                "UPDATE agent_keys SET revoked_at = NOW() WHERE agent_id = $1 AND revoked_at IS NULL",
                agent_id,
            )
            # Hard delete agent_states row
            await conn.execute(
                "DELETE FROM agent_states WHERE agent_id = $1",
                agent_id,
            )
    logger.info("agent_deleted user=%s agent=%s", user.user_id, agent_id)
    return {"ok": True, "agent_id": agent_id, "message": "Помощник удалён, api_keys revoke'нуты"}


# ─────────────────────────────────────────────────────────────────────────
# /user/account — soft delete
# ─────────────────────────────────────────────────────────────────────────
@router.delete("/account")
async def delete_account(request: Request):
    """Soft delete аккаунта с 30-дневной отсрочкой.

    • accounts.deleted_at = NOW() — аккаунт «помечен на удаление»
    • Все сессии отозваны
    • Через 30 дней worker.py физически удалит row (CASCADE по FK)

    Безопасность: НЕ удаляем сразу, чтобы дать восстановить если случайно.
    """
    user = await require_user(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "UPDATE accounts SET deleted_at = NOW() WHERE user_id = $1::uuid",
                user.user_id,
            )
            await conn.execute(
                "UPDATE sessions SET revoked = TRUE, revoked_at = NOW() "
                "WHERE user_id = $1::uuid AND NOT revoked",
                user.user_id,
            )
    logger.warning("account_soft_deleted user_id=%s email=%s", user.user_id, user.email)
    return {
        "ok": True,
        "deleted_at": datetime.utcnow().isoformat(),
        "will_be_removed_in_days": 30,
        "message": "Аккаунт помечен на удаление. Чтобы восстановить — напишите на support до окончания 30 дней.",
    }
