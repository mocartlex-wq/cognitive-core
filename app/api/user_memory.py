"""The signed-in owner's original memory entries and private annotations."""
import base64
from datetime import datetime
from uuid import UUID

from asyncpg import UniqueViolationError
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.db.postgres import get_pool
from app.security.middleware import require_user
from app.security.session import Session
from app.security.session_origin import require_same_origin_write
from app.services.memory_records import read_record

router = APIRouter(prefix="/user/memory", tags=["user"])

# Older cognitive_remember rows have no kind. Recognize their actual schema,
# not every L1 event containing a "task" (e.g. operational/inbox messages).
VISIBLE = """e.owner_user_id = $1::uuid AND e.raw_payload ? 'task'
    AND jsonb_typeof(e.raw_payload->'task') = 'string'
    AND e.domain NOT IN ('agent_inbox', 'agent_lifecycle', 'rooms', 'room_messages')
    AND (e.raw_payload->>'kind' IN ('session_note', 'memory_document')
         OR (NOT e.raw_payload ? 'kind'
             AND e.raw_payload ?| ARRAY['result','lessons','feedback']
             AND e.raw_payload - ARRAY['task','result','lessons','feedback','tools_used','checkpoint',
                                       'session_id','chat_id']::text[] = '{}'::jsonb))"""
SESSION_ID = """COALESCE(
    CASE WHEN jsonb_typeof(e.raw_payload #> '{checkpoint,session_id}')='string'
         THEN NULLIF(e.raw_payload #>> '{checkpoint,session_id}', '') END,
    CASE WHEN jsonb_typeof(e.raw_payload->'session_id')='string' THEN NULLIF(e.raw_payload->>'session_id', '') END,
    CASE WHEN jsonb_typeof(e.raw_payload->'chat_id')='string' THEN NULLIF(e.raw_payload->>'chat_id', '') END)"""
# Some clients report both a stable conversation and a run ID. Prefer the
# conversation. In cognitive_remember the older session_id field is the chat ID.
CHAT_ID = """COALESCE(
    CASE WHEN jsonb_typeof(e.raw_payload->'chat_id')='string' THEN NULLIF(e.raw_payload->>'chat_id', '') END,
    """ + SESSION_ID + ")"


async def _viewer(request: Request, response: Response) -> Session:
    response.headers["Cache-Control"] = "private, no-store"
    return await require_user(request)


class CommentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def valid_text(cls, text: str) -> str:
        if "\x00" in text:
            raise ValueError("Недопустимый символ в комментарии")
        return text


class AssistantName(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def valid_name(cls, name: str | None) -> str | None:
        if name is not None and any(ord(char) < 32 for char in name):
            raise ValueError("Недопустимый символ в имени")
        return name


class AssistantBinding(AssistantName):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    assistant_id: UUID | None = None

    @model_validator(mode="after")
    def one_assistant(self):
        if (self.name is None) == (self.assistant_id is None):
            raise ValueError("Выберите помощника или введите новое имя")
        return self


def _decode_cursor(cursor):
    if cursor is None:
        return None, None
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True).decode("ascii")
        date, rid = raw.split("|")
        date = datetime.fromisoformat(date)
        if date.tzinfo is None:
            raise ValueError()
        return date, UUID(rid)
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Неверный указатель страницы") from None


def _page(rows, limit, date_field):
    items = [dict(row) for row in rows[:limit]]
    cursor = None
    if len(rows) > limit:
        last = items[-1]
        raw = f"{last[date_field].isoformat()}|{last['id']}".encode("ascii")
        cursor = base64.urlsafe_b64encode(raw).decode("ascii")
    return {"items": items, "next_cursor": cursor}


def _field(name):
    # Nested structures (including arbitrary event payloads) are never returned as text.
    return f"CASE WHEN jsonb_typeof(e.raw_payload->'{name}')='string' THEN e.raw_payload->>'{name}' ELSE '' END"


async def _records(owner, *, limit, record_id=None, agent=None, assistant_id=None, session_id=None,
                   domain=None, q=None, cursor=None, preview=True):
    where = [VISIBLE]
    args = [owner]

    def arg(value):
        if isinstance(value, str) and "\x00" in value:
            raise HTTPException(422, "Недопустимый символ в фильтре")
        args.append(value)
        return f"${len(args)}"

    if record_id is not None:
        where.append(f"e.id={arg(record_id)}::uuid")
    if agent:
        term = arg(agent)
        where.append(f"(lower(e.source_agent)=lower({term}) OR lower(a.agent_label)=lower({term}))")
    if assistant_id is not None:
        where.append(f"b.assistant_id={arg(assistant_id)}::uuid")
    if session_id:
        key = arg(session_id)
        where.append(f"({CHAT_ID}={key} OR {SESSION_ID}={key})")
    if domain:
        where.append(f"e.domain={arg(domain)}")
    if q:
        term = arg(q)
        where.append("(" + " OR ".join(f"strpos(lower({_field(k)}), lower({term}))>0" for k in ("task", "result", "lessons")) + ")")
    if cursor is not None:
        ts, rid = _decode_cursor(cursor)
        where.append(f"(e.timestamp,e.id)<({arg(ts)}::timestamptz,{arg(rid)}::uuid)")

    fields = []
    truncated = []
    for key, size in (("task", 240), ("result", 700), ("lessons", 350)):
        val = _field(key)
        fields.append(f"left({val},{size}) AS {key}" if preview else f"{val} AS {key}")
        if preview:
            truncated.append(f"length({val})>{size}")

    sql = f"""
        SELECT e.id, e.timestamp, e.source_agent, a.agent_label, e.domain, {SESSION_ID} AS session_id,
               {CHAT_ID} AS chat_id, b.assistant_id, helper.name AS assistant_name,
               COALESCE(e.raw_payload->>'kind', CASE WHEN e.raw_payload->'checkpoint'->>'schema_version'='1'
                                                THEN 'checkpoint' ELSE 'memory' END) AS kind,
               CASE WHEN e.raw_payload #>> '{{checkpoint,status}}'
                    IN ('unknown','in_progress','blocked','awaiting_review','completed','cancelled')
                    THEN e.raw_payload #>> '{{checkpoint,status}}' END AS status,
               {', '.join(fields)}, ({' OR '.join(truncated) or 'false'}) AS truncated,
               (SELECT count(*) FROM owner_memory_comments c
                WHERE c.record_id=e.id AND c.owner_user_id=e.owner_user_id) AS comment_count
        FROM l1_raw_events e
        LEFT JOIN agent_states a ON a.agent_id=e.source_agent AND a.owner_user_id=e.owner_user_id
        LEFT JOIN owner_memory_assistant_chats b ON b.owner_user_id=e.owner_user_id
            AND b.source_agent=e.source_agent AND b.chat_id={CHAT_ID}
        LEFT JOIN owner_memory_assistants helper ON helper.owner_user_id=b.owner_user_id AND helper.id=b.assistant_id
        WHERE {' AND '.join(where)}
        ORDER BY e.timestamp DESC, e.id DESC LIMIT {arg(limit + 1)}
    """
    pool = await get_pool()
    return _page(await pool.fetch(sql, *args), limit, "timestamp")


@router.get("/records")
async def list_records(user: Session = Depends(_viewer), record_id: UUID | None = None,
                       agent: str | None = Query(None, max_length=160),
                       assistant_id: UUID | None = None,
                       session_id: str | None = Query(None, max_length=200),
                       domain: str | None = Query(None, max_length=64), q: str | None = Query(None, max_length=200),
                       limit: int = Query(25, ge=1, le=100), cursor: str | None = Query(None, max_length=180)):
    return await _records(user.user_id, record_id=record_id, agent=agent, assistant_id=assistant_id, session_id=session_id,
                          domain=domain, q=q, limit=limit, cursor=cursor)


@router.get("/records/{record_id}")
async def record_detail(record_id: UUID, user: Session = Depends(_viewer)):
    page = await _records(user.user_id, record_id=record_id, limit=1, preview=False)
    if not page["items"]:
        raise HTTPException(404, "Запись не найдена")
    record = page["items"][0]
    pool = await get_pool()
    source = await read_record(pool, str(record_id), user.user_id) or {}
    checkpoint = source.get("checkpoint") or {}
    next_step = checkpoint.get("next_step")
    evidence = checkpoint.get("evidence")
    latest_id = source.get("latest_id")
    if latest_id and latest_id != str(record_id):
        visible = await pool.fetchval(f"SELECT 1 FROM l1_raw_events e WHERE {VISIBLE} AND e.id=$2::uuid",
                                      user.user_id, latest_id)
        if not visible:
            latest_id = None
    record.update(is_latest=source.get("is_latest"), latest_id=latest_id,
                  next_step=next_step[:2000] if isinstance(next_step, str) else None,
                  evidence=[item[:2000] for item in evidence[:20] if isinstance(item, str)] if isinstance(evidence, list) else [])
    return record


@router.get("/assistants")
async def list_assistants(user: Session = Depends(_viewer)):
    pool = await get_pool()
    rows = await pool.fetch("""
        SELECT id, name FROM owner_memory_assistants
        WHERE owner_user_id=$1 ORDER BY lower(name), id
    """, user.user_id)
    return {"items": [dict(row) for row in rows]}


@router.patch("/assistants/{assistant_id}")
async def rename_assistant(assistant_id: UUID, body: AssistantName, request: Request,
                           user: Session = Depends(_viewer)):
    require_same_origin_write(request)
    pool = await get_pool()
    try:
        row = await pool.fetchrow("""
            UPDATE owner_memory_assistants SET name=$3
            WHERE owner_user_id=$1 AND id=$2 RETURNING id, name
        """, user.user_id, assistant_id, body.name)
    except UniqueViolationError:
        raise HTTPException(409, "Помощник с таким именем уже есть") from None
    if row is None:
        raise HTTPException(404, "Помощник не найден")
    return dict(row)


@router.put("/records/{record_id}/assistant")
async def bind_assistant(record_id: UUID, body: AssistantBinding, request: Request,
                         user: Session = Depends(_viewer)):
    require_same_origin_write(request)
    owner = user.user_id
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        record = await conn.fetchrow(f"""
            SELECT e.source_agent, {CHAT_ID} AS chat_id FROM l1_raw_events e
            WHERE {VISIBLE} AND e.id=$2 FOR SHARE
        """, owner, record_id)
        if record is None:
            raise HTTPException(404, "Запись не найдена")
        chat = record["chat_id"]
        if not chat or len(chat) > 200:
            raise HTTPException(422, "В записи нет подходящего ID чата")
        source = record["source_agent"]
        if body.assistant_id is None:
            assistant = await conn.fetchrow("""
                INSERT INTO owner_memory_assistants(owner_user_id,name) VALUES($1,$2)
                ON CONFLICT (owner_user_id, lower(name)) DO NOTHING RETURNING id, name
            """, owner, body.name)
            if assistant is None:
                # Retry of an acknowledged naming operation is safe for the same chat.
                assistant = await conn.fetchrow("""
                    SELECT a.id, a.name FROM owner_memory_assistant_chats b
                    JOIN owner_memory_assistants a ON a.owner_user_id=b.owner_user_id AND a.id=b.assistant_id
                    WHERE b.owner_user_id=$1 AND b.source_agent=$2 AND b.chat_id=$3 AND lower(a.name)=lower($4)
                """, owner, source, chat, body.name)
                if assistant is None:
                    raise HTTPException(409, "Это имя уже используется. Выберите помощника из списка.")
        else:
            assistant = await conn.fetchrow("""
                SELECT id, name FROM owner_memory_assistants WHERE owner_user_id=$1 AND id=$2
            """, owner, body.assistant_id)
            if assistant is None:
                raise HTTPException(404, "Помощник не найден")

        binding = await conn.fetchval("""
            INSERT INTO owner_memory_assistant_chats(owner_user_id,source_agent,chat_id,assistant_id)
            VALUES($1,$2,$3,$4)
            ON CONFLICT (owner_user_id, source_agent, chat_id) DO NOTHING RETURNING assistant_id
        """, owner, source, chat, assistant["id"])
        if binding is None:
            binding = await conn.fetchval("""
                SELECT assistant_id FROM owner_memory_assistant_chats
                WHERE owner_user_id=$1 AND source_agent=$2 AND chat_id=$3
            """, owner, source, chat)
        if binding != assistant["id"]:
            raise HTTPException(409, "У этого чата уже есть помощник. Обновите страницу.")
    return dict(assistant)


async def _require_record(conn, owner, record_id, *, lock=False):
    # Keep the source and its owner stable while adding or replaying an annotation.
    sql = f"SELECT 1 FROM l1_raw_events e WHERE {VISIBLE} AND e.id=$2"
    if lock:
        sql += " FOR UPDATE"
    if not await conn.fetchval(sql, owner, record_id):
        raise HTTPException(404, "Запись не найдена")


@router.get("/records/{record_id}/comments")
async def list_comments(record_id: UUID, user: Session = Depends(_viewer),
                        limit: int = Query(50, ge=1, le=100), cursor: str | None = Query(None, max_length=180)):
    ts, rid = _decode_cursor(cursor)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _require_record(conn, user.user_id, record_id)
        rows = await conn.fetch("""
            SELECT id, text, created_at FROM owner_memory_comments
            WHERE record_id=$1 AND owner_user_id=$2
              AND ($3::timestamptz IS NULL OR (created_at,id)<($3,$4::uuid))
            ORDER BY created_at DESC,id DESC LIMIT $5
        """, record_id, user.user_id, ts, rid, limit + 1)
    return _page(rows, limit, "created_at")


@router.post("/records/{record_id}/comments")
async def add_comment(record_id: UUID, body: CommentInput, request: Request, user: Session = Depends(_viewer)):
    require_same_origin_write(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        await _require_record(conn, user.user_id, record_id, lock=True)
        row = await conn.fetchrow("""
            INSERT INTO owner_memory_comments(record_id,owner_user_id,request_id,text)
            VALUES ($1,$2,$3,$4) ON CONFLICT (owner_user_id,request_id) DO NOTHING
            RETURNING id,text,created_at
        """, record_id, user.user_id, body.request_id, body.text)
        if row is not None:
            # Retention rechecks this predicate after a concurrent row lock.
            await conn.execute("""
                UPDATE l1_raw_events SET has_owner_comment=true
                WHERE id=$1 AND owner_user_id=$2 AND NOT has_owner_comment
            """, record_id, user.user_id)
        else:
            row = await conn.fetchrow("""
                SELECT id,text,created_at FROM owner_memory_comments
                WHERE owner_user_id=$1 AND request_id=$2 AND record_id=$3 AND text=$4
            """, user.user_id, body.request_id, record_id, body.text)
            if row is None:
                raise HTTPException(409, "Идентификатор повтора уже использован для другого комментария")
    return dict(row)
