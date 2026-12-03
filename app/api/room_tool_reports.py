"""Authenticated bridge reports. Only curated names and call receipts are stored."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from app.db.postgres import get_pool
from app.security.auth import lookup_db_agent_key
from app.security.middleware import Session, require_user

router = APIRouter(prefix="/user/rooms", tags=["user"])

TOOL_LABELS = {
    "Read": "Чтение файлов",
    "Grep": "Поиск по тексту",
    "Glob": "Поиск файлов",
    "cognitive_recall": "Поиск в памяти",
    "cognitive_list": "Список записей памяти",
    "cognitive_domains": "Разделы памяти",
    "cognitive_my_team": "Состав команды",
    "cognitive_health": "Проверка сервиса памяти",
    "ffmpeg": "Обработка медиа",
    "ffprobe": "Проверка параметров медиа",
    "media_upload": "Загрузка медиа",
}
SKILL_LABELS = {
    "agent-tooling-review": "Проверка инструментов агентов",
    "frontend-design": "Дизайн интерфейсов",
    "webapp-testing": "Тестирование веб-приложений",
    "playwright-cli": "Проверка в браузере через Playwright",
}
AGENT_PROFILES = {
    "kimi-code": ("kimi-local", frozenset((
        "Read", "Grep", "Glob", "cognitive_recall", "cognitive_list",
        "cognitive_domains", "cognitive_my_team", "cognitive_health",
    ))),
    "qwen": ("qwen-text", frozenset()),
    "deepseek": ("deepseek-bridge", frozenset(("cognitive_recall",))),
    "codex-desktop": ("codex-desktop", frozenset(("ffmpeg", "ffprobe", "media_upload"))),
}
AgentId = Literal["kimi-code", "qwen", "deepseek", "codex-desktop"]
ToolId = Literal[
    "Read", "Grep", "Glob", "cognitive_recall", "cognitive_list", "cognitive_domains",
    "cognitive_my_team", "cognitive_health", "ffmpeg", "ffprobe", "media_upload",
]
SkillId = Literal["agent-tooling-review", "frontend-design", "webapp-testing", "playwright-cli"]
FRESHNESS = timedelta(seconds=180)
RETENTION = timedelta(days=30)
CLOCK_TOLERANCE = timedelta(seconds=30)


def require_timestamp_string(value):
    if not isinstance(value, str):
        raise ValueError("Укажите строку ISO 8601 с часовым поясом.")
    return datetime.fromisoformat(value)


Timestamp = Annotated[AwareDatetime, BeforeValidator(require_timestamp_string)]


class ToolProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: AgentId
    profile: Literal["kimi-local", "qwen-text", "deepseek-bridge", "codex-desktop"]
    observed_at: Timestamp
    tools: list[ToolId] = Field(max_length=8)
    skills: list[SkillId] = Field(default_factory=list, max_length=4)
    coverage: Literal["complete", "partial"]
    event_coverage: Literal["complete", "partial", "none"]

    @model_validator(mode="after")
    def check_agent_profile(self):
        name, tools = AGENT_PROFILES[self.agent_id]
        if self.profile != name or not tools.issuperset(self.tools) or len(self.tools) != len(set(self.tools)):
            raise ValueError("Профиль или перечень инструментов не соответствует агенту.")
        if self.skills and (self.agent_id != "codex-desktop" or len(self.skills) != len(set(self.skills))):
            raise ValueError("Эти навыки допустимы только в профиле GPT на ПК, без повторов.")
        return self


class ToolEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: AgentId
    source_id: UUID
    tool: ToolId
    status: Literal["ok", "error"]
    at: Timestamp
    call_id: UUID

    @model_validator(mode="after")
    def check_agent_tool(self):
        if self.tool not in AGENT_PROFILES[self.agent_id][1]:
            raise ValueError("Инструмент не предусмотрен для канала агента.")
        return self


class ToolReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profiles: list[ToolProfile] = Field(default_factory=list, max_length=4)
    events: list[ToolEvent] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def check_profile_count(self):
        if not self.profiles and not self.events:
            raise ValueError("Пустой отчёт.")
        if len({profile.agent_id for profile in self.profiles}) != len(self.profiles):
            raise ValueError("В отчёте должен быть один профиль на агента.")
        return self


async def room_owner(conn, room_id: UUID, owner_id: UUID, *, lock=False):
    query = "SELECT owner_user_id FROM rooms WHERE id = $1"
    row = await conn.fetchrow(query + (" FOR NO KEY UPDATE" if lock else ""), room_id)
    if row is None:
        raise HTTPException(404, "Комната не найдена")
    if row["owner_user_id"] is None or str(row["owner_user_id"]) != str(owner_id):
        raise HTTPException(403, "Данные инструментов доступны владельцу комнаты")


async def validate_scope(conn, room_id, owner_id, agents, events):
    eligible = await conn.fetch(
        """
        SELECT p.agent_id FROM room_participants p
        LEFT JOIN agent_states a ON a.agent_id = p.agent_id
        WHERE p.room_id = $1 AND p.agent_id = ANY($2::text[])
          AND (a.owner_user_id IS NULL OR a.owner_user_id = $3)
        """,
        room_id, list(agents), owner_id,
    )
    if {r["agent_id"] for r in eligible} != agents:
        raise HTTPException(422, "Агент не относится к этой комнате")
    if not events:
        return
    replies = await conn.fetch(
        """
        SELECT id, from_agent, created_at FROM room_messages
        WHERE room_id = $1 AND id = ANY($2::uuid[]) AND msg_type IN ('message', 'answer')
          AND COALESCE(metadata->>'origin', 'live') = 'live'
        """,
        room_id, list({event.source_id for event in events}),
    )
    by_id = {row["id"]: row for row in replies}
    for event in events:
        reply = by_id.get(event.source_id)
        if reply is None or reply["from_agent"] != event.agent_id or event.at > reply["created_at"] + CLOCK_TOLERANCE:
            raise HTTPException(422, "Вызов не относится к указанному ответу")


async def store_events(conn, room_id, owner_id, events):
    if not events:
        return
    values = [
        (owner_id, room_id, item.call_id, item.agent_id, item.source_id, item.tool, item.status, item.at)
        for item in events
    ]
    await conn.executemany(
        """
        INSERT INTO room_tool_events (owner_user_id, room_id, call_id, agent_id, source_id, tool, status, at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING
        """,
        values,
    )
    stored = await conn.fetch(
        """
        SELECT call_id, agent_id, source_id, tool, status, at FROM room_tool_events
        WHERE owner_user_id = $1 AND room_id = $2 AND call_id = ANY($3::uuid[])
        """,
        owner_id, room_id, [item.call_id for item in events],
    )
    by_call = {row["call_id"]: tuple(row.values()) for row in stored}
    if any(by_call.get(value[2]) != value[2:] for value in values):
        raise HTTPException(409, "Этот call_id уже связан с другим вызовом")


@router.post("/{room_id}/tool-reports")
async def report_room_tools(room_id: UUID, body: ToolReport, request: Request):
    key = request.headers.get("X-API-Key")
    if not key:
        raise HTTPException(401, "Требуется ключ источника")

    pool = await get_pool()
    async with pool.acquire() as conn:
        source = await lookup_db_agent_key(conn, key, include_owner=True)
        if source is None:
            raise HTTPException(401, "Недействительный ключ источника")
        owner_id = source["owner_user_id"]
        if source["agent_id"] != "codex-desktop" or owner_id is None:
            raise HTTPException(403, "Ключ не принадлежит источнику отчётов комнаты")

        async with conn.transaction():
            await room_owner(conn, room_id, owner_id, lock=True)
            now = datetime.now(timezone.utc)
            if any(item.observed_at > now + CLOCK_TOLERANCE for item in body.profiles):
                raise HTTPException(422, "Время профиля некорректно")
            if any(not now - RETENTION <= item.at <= now + CLOCK_TOLERANCE for item in body.events):
                raise HTTPException(422, "Вызов за пределами срока хранения")
            agents = {item.agent_id for item in (*body.profiles, *body.events)}
            await validate_scope(conn, room_id, owner_id, agents, body.events)
            fresh_profiles = [item for item in body.profiles if item.observed_at > now - FRESHNESS]
            for item in fresh_profiles:
                await conn.execute(
                    """
                    INSERT INTO room_tool_profiles (
                        owner_user_id, room_id, agent_id, profile, observed_at,
                        expires_at, tools, skills, coverage, event_coverage
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    ON CONFLICT (owner_user_id, room_id, agent_id) DO UPDATE SET
                        profile = EXCLUDED.profile, observed_at = EXCLUDED.observed_at,
                        expires_at = EXCLUDED.expires_at, tools = EXCLUDED.tools, skills = EXCLUDED.skills,
                        coverage = EXCLUDED.coverage, event_coverage = EXCLUDED.event_coverage
                    WHERE room_tool_profiles.observed_at < EXCLUDED.observed_at
                    """,
                    owner_id, room_id, item.agent_id, item.profile, item.observed_at,
                    min(item.observed_at, now) + FRESHNESS, item.tools, item.skills, item.coverage, item.event_coverage,
                )
            await store_events(conn, room_id, owner_id, body.events)
    return {"ok": True, "profiles": len(fresh_profiles), "events": len({item.call_id for item in body.events})}


@router.get("/{room_id}/tool-reports")
async def get_room_tools(
    room_id: UUID, response: Response, source_id: UUID | None = None, user: Session = Depends(require_user),
):
    response.headers["Cache-Control"] = "no-store"
    owner_id = user.user_id
    pool = await get_pool()
    async with pool.acquire() as conn:
        await room_owner(conn, room_id, owner_id)
        if source_id is None:
            profiles = await conn.fetch(
                """
                SELECT t.agent_id, t.profile, t.observed_at, t.expires_at, t.tools, t.skills, t.coverage, t.event_coverage
                FROM room_tool_profiles t JOIN room_participants p USING (room_id, agent_id)
                WHERE t.owner_user_id = $1 AND t.room_id = $2 AND t.expires_at > NOW()
                ORDER BY t.agent_id
                """,
                owner_id, room_id,
            )
            return {"profiles": [
                {**dict(row), "tools": [{"id": name, "label": TOOL_LABELS[name]} for name in row["tools"]],
                 "skills": [{"id": name, "label": SKILL_LABELS[name]} for name in row["skills"]]}
                for row in profiles
            ]}

        exists = await conn.fetchval("SELECT 1 FROM room_messages WHERE room_id = $1 AND id = $2", room_id, source_id)
        if not exists:
            raise HTTPException(404, "Ответ не найден в этой комнате")
        events = await conn.fetch(
            """
            SELECT call_id, agent_id, source_id, tool, status, at FROM room_tool_events
            WHERE owner_user_id = $1 AND room_id = $2 AND source_id = $3 AND at >= NOW() - $4::interval
            ORDER BY at DESC, call_id LIMIT 101
            """,
            owner_id, room_id, source_id, RETENTION,
        )
    return {"events": [{**dict(row), "label": TOOL_LABELS[row["tool"]]} for row in events[:100]],
            "has_more": len(events) > 100}
