#!/usr/bin/env python3
# Cognitive Rooms — virtual collaboration spaces для cross-platform agents.
# HTTP API on port 9098 + NATS subjects room.<id>.events for live wake.
#
# Endpoints:
#   POST   /rooms                     create room (returns api_key)
#   GET    /rooms                     list rooms (admin)
#   POST   /rooms/<id>/join           agent joins (X-Room-Key header)
#   POST   /rooms/<id>/post           post message
#   POST   /rooms/<id>/ask            ask question + wait_for=[agents] + timeout
#                                     LONG-POLL until answered or timeout
#   POST   /rooms/<id>/answer/<qid>   answer pending question
#   POST   /rooms/<id>/conductor      set/clear conductor {"agent_id": id|null}
#   GET    /rooms/<id>/messages       list messages (since=ts)
#   GET    /rooms/<id>/pending        pending questions
#   GET    /rooms/<id>/participants   list participants
#
# Auth model:
#   - Room api_key (one per room, distributed by creator to participants)
#   - Sent via X-Room-Key header
#   - Cross-platform: Claude Code, ChatGPT, any HTTP client
#
# Wake mechanism:
#   - PG NOTIFY 'room_event' fires on new message
#   - cognitive-pg-to-nats publishes to NATS subject room.<id>.events
#   - Sleeping agents subscribed via NATS WS get push
#   - Asker waits via long-poll (up to timeout) — does NOT sleep

import hmac, os, sys, json, time, re, secrets, threading, subprocess, http.server
import urllib.parse
from datetime import datetime, timezone

PORT = int(os.environ.get("ROOMS_PORT", "9098"))
DEFAULT_QUESTION_TIMEOUT = 600  # 10 min default wait
LONG_POLL_INTERVAL = 1.0  # seconds
PROXY_FALLBACK_AFTER_SEC = int(os.environ.get("PROXY_FALLBACK_AFTER", "5"))  # try real agent 5s, then proxy
ONLINE_THRESHOLD_SEC = 90  # last_seen_at within 90s = online

# Потолок длины сообщения. Выбран с запасом: реальные реплики агентов в проде
# доходят до ~3.5 тыс. символов (разбор инцидента с логами), поэтому 32 тыс.
# никого не стеснит, но остановит цикл, набивающий комнату.
MAX_MESSAGE_CHARS = int(os.environ.get("ROOMS_MAX_MESSAGE_CHARS", "32000"))
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"

# CORS allowlist — reuse the FastAPI env var so rooms and the main API agree.
# If unset → fall back to wildcard for dev convenience (no breakage on existing
# deploys); if set → only echo back origins that appear in the CSV.
_CORS_ORIGINS = [
    o.strip()
    for o in os.environ.get("CORS_ORIGINS_CSV", "").split(",")
    if o.strip()
]


def _cors_origin_for(request_origin):
    """Pick the Access-Control-Allow-Origin value for an inbound request.

    Returns '*' when no allowlist is configured (back-compat), the matching
    origin when it is configured AND the request origin is on it, and None
    when the allowlist is configured and the origin is not allowed (in which
    case the header is omitted so the browser blocks the cross-origin call)."""
    if not _CORS_ORIGINS:
        return "*"
    if request_origin and request_origin in _CORS_ORIGINS:
        return request_origin
    return None


try:
    import psycopg
    _HAVE_PSYCOPG = True
except ImportError:
    _HAVE_PSYCOPG = False

_PG_CONN = None
_PG_CONN_LOCK = threading.Lock()


def _get_pg_password():
    """Resolve the Postgres password from a single source of truth.

    Order: POSTGRES_PASSWORD env var -> POSTGRES_PASSWORD line in the deploy
    .env file (COGCORE_ENV_FILE or /opt/cognitive-core/.env) -> live
    `docker exec cognitive_postgres printenv` (legacy fallback). Reading from
    .env means a password rotation needs no postgres recreate — rooms picks up
    the new value on its next (re)connect.
    """
    pw = os.environ.get("POSTGRES_PASSWORD")
    if pw:
        return pw.strip()
    env_path = os.environ.get("COGCORE_ENV_FILE", "/opt/cognitive-core/.env")
    try:
        with open(env_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("POSTGRES_PASSWORD="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
    except Exception:
        pass
    try:
        return subprocess.run(
            ["docker", "exec", "cognitive_postgres", "printenv", "POSTGRES_PASSWORD"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        return ""


def _build_pg_dsn():
    """Build a Postgres DSN from the live container IP + resolved password.

    Shared by the pooled pg() connection and by the dedicated LISTEN connection
    used by the /wait long-poll endpoint.
    """
    pwd = _get_pg_password()
    ip = subprocess.run(
        ["docker", "inspect", "cognitive_postgres",
         "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"],
        capture_output=True, text=True, timeout=5,
    ).stdout.strip().splitlines()[0]
    return f"postgresql://cognitive:{pwd}@{ip}:5432/cognitive_core"


def _get_pg_conn():
    """Get or create psycopg connection (auto-reconnect)."""
    global _PG_CONN
    with _PG_CONN_LOCK:
        if _PG_CONN is not None:
            try:
                with _PG_CONN.cursor() as cur:
                    cur.execute("SELECT 1")
                return _PG_CONN
            except Exception:
                try:
                    _PG_CONN.close()
                except Exception:
                    pass
                _PG_CONN = None
        _PG_CONN = psycopg.connect(_build_pg_dsn(), autocommit=True)
        return _PG_CONN


def pg(query, params=None, timeout=10):
    """Execute SQL via psycopg — properly handles multi-line text + arrays.
    Returns (rows_as_list_of_lists, error_str_or_None).
    Arrays returned as Python lists are converted to {x,y,z} string format
    для backward compat с existing parsers."""
    if not _HAVE_PSYCOPG:
        return _pg_subprocess_fallback(query, params, timeout)
    try:
        conn = _get_pg_conn()
        with conn.cursor() as cur:
            if params:
                cur.execute(query, params)
            else:
                cur.execute(query)
            try:
                rows = cur.fetchall()
                # Convert each cell:
                #   - lists → "{a,b,c}" PG-array format
                #   - None → ""
                #   - everything else → str()
                out = []
                for row in rows:
                    out_row = []
                    for c in row:
                        if c is None:
                            out_row.append("")
                        elif isinstance(c, list):
                            out_row.append("{" + ",".join(str(x) for x in c) + "}")
                        else:
                            out_row.append(str(c))
                    out.append(out_row)
                return out, None
            except psycopg.ProgrammingError:
                return [], None
    except Exception as e:
        try:
            conn = _get_pg_conn()
            conn.rollback()
        except Exception:
            pass
        return [], str(e)


_FALLBACK_WARNED = set()


def _warn_once(kind, message):
    """Предупредить о переходе в аварийный режим — но один раз, не на каждый запрос.

    Переходы в запасные пути (psycopg → docker exec psql, LISTEN → опрос)
    происходили БЕСШУМНО: сервис продолжал отвечать, но работал медленнее и
    иначе, и понять это по логам было нельзя. Молчаливая деградация — худший
    вид отказа: она не чинится, потому что её не видно.
    """
    if kind in _FALLBACK_WARNED:
        return
    _FALLBACK_WARNED.add(kind)
    sys.stderr.write(f"[rooms] ДЕГРАДАЦИЯ: {message}\n")


def _pg_subprocess_fallback(query, params, timeout):
    """Original subprocess-based pg() — fallback if psycopg unavailable."""
    _warn_once(
        "pg-subprocess",
        "psycopg недоступен — запросы идут через docker exec psql "
        "(процесс на каждый запрос, заметно медленнее)",
    )
    if params:
        for p in params:
            if isinstance(p, str):
                pe = p.replace("'", "''")
                query = query.replace("%s", f"'{pe}'", 1)
            elif p is None:
                query = query.replace("%s", "NULL", 1)
            elif isinstance(p, (list, tuple)):
                arr = "ARRAY[" + ",".join("'" + str(x).replace("'", "''") + "'" for x in p) + "]::TEXT[]"
                query = query.replace("%s", arr, 1)
            else:
                query = query.replace("%s", str(p), 1)
    result = subprocess.run(
        ["docker", "exec", "cognitive_postgres", "psql", "-U", "cognitive",
         "-d", "cognitive_core", "-t", "-A", "-F", "\x1f", "-c", query],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if result.returncode != 0:
        return [], result.stderr
    rows = []
    for line in result.stdout.strip().splitlines():
        if not line.strip():
            continue
        rows.append(line.split("\x1f"))
    return rows, None


def gen_api_key():
    return "rk_" + secrets.token_urlsafe(32)


def create_room(name, description, created_by):
    """Создать комнату. owner_user_id берём у создателя-агента.

    Без этого комната остаётся БЕЗ ВЛАДЕЛЬЦА: в интерфейсе владелец видит себя
    «участником» и не может ни переименовать её, ни удалить — при том что
    создана она его же агентом. Так вышло со всеми комнатами, заведёнными через
    агентский путь (orchestra, AI-CRM ↔ cognitive-core). Та же природа, что у
    записей журнала без owner_user_id: владелец не протягивался от агента.
    """
    api_key = gen_api_key()
    rows, err = pg(
        "INSERT INTO rooms (name, description, created_by, api_key, owner_user_id) "
        "VALUES (%s, %s, %s, %s, "
        "        (SELECT owner_user_id FROM agent_states WHERE agent_id = %s)) "
        "RETURNING id::text;",
        [name, description, created_by, api_key, created_by],
    )
    if err or not rows:
        return None, err or "create failed"
    room_id = rows[0][0]
    return {"room_id": room_id, "api_key": api_key, "name": name}, None


def get_room_by_key(api_key):
    rows, err = pg(
        "SELECT id::text, name, status, conductor_agent_id, room_mode "
        "FROM rooms WHERE api_key = %s AND room_mode IS DISTINCT FROM 'bound_routes';",
        [api_key],
    )
    if err or not rows:
        return None
    r = rows[0]
    return {
        "room_id": r[0], "name": r[1], "status": r[2],
        # pg() maps SQL NULL -> "" ; normalize conductor to None for the API.
        "conductor_agent_id": (r[3] or None),
        "room_mode": (r[4] or "plain"),
    }


def join_room(room_id, agent_id, platform="unknown"):
    rows, err = pg(
        "INSERT INTO room_participants (room_id, agent_id, platform) VALUES (%s::uuid, %s, %s) "
        "ON CONFLICT (room_id, agent_id) DO UPDATE SET last_seen_at = NOW(), platform = EXCLUDED.platform;",
        [room_id, agent_id, platform],
    )
    return err is None


# ---------------------------------------------------------------------------
# Conductor V1 — пользователь > дирижёр > агенты.
# ---------------------------------------------------------------------------
def get_conductor(room_id):
    """Return the room's conductor agent_id or None (empty/missing => None)."""
    rows, err = pg(
        "SELECT conductor_agent_id FROM rooms WHERE id = %s::uuid;",
        [room_id],
    )
    if err or not rows:
        return None
    val = rows[0][0]
    # pg() maps SQL NULL to "" — treat empty string as "no conductor".
    return val if val else None


def set_conductor(room_id, agent_id):
    """Assign (or clear, when agent_id is None) the room's conductor.

    room_mode follows: 'conductor_v1' when a conductor is set, 'plain' otherwise.
    Returns (mode_str, error_str_or_None).
    """
    mode = "conductor_v1" if agent_id else "plain"
    _rows, err = pg(
        "UPDATE rooms SET conductor_agent_id = %s, room_mode = %s WHERE id = %s::uuid;",
        [agent_id, mode, room_id],
    )
    if err:
        return None, err
    return mode, None


def _auth_agent_key(headers):
    """Возвращает agent_id по X-API-Key или None.

    Сервис комнат живёт вне FastAPI и не может позвать app.security.auth,
    поэтому проверка ключа сделана здесь — минимальная и только для тех
    операций, где одного ключа комнаты недостаточно (создание комнаты).

    Сравнение по точному совпадению ключа, отозванные не принимаются.
    """
    key = (headers.get("X-API-Key") or "").strip()
    if not key or len(key) > 200:
        return None
    rows, err = pg(
        "SELECT agent_id FROM agent_keys WHERE api_key = %s AND revoked_at IS NULL LIMIT 1;",
        [key],
    )
    if err:
        sys.stderr.write(f"[rooms] проверка ключа агента не удалась: {err}\n")
        return None
    return rows[0][0] if rows and rows[0] and rows[0][0] else None


def _is_registered_agent(agent_id):
    """True if agent_id is a real runtime agent (row in agent_states).

    Anti-loop guard for unaddressed→conductor bridging: only messages from
    NON-agents (owner / owner-test / a human) are bridged to the conductor.
    Agent replies and the synthetic 'system' author must never be bridged,
    otherwise conductor reply -> agent -> conductor would loop forever.
    """
    if not agent_id or agent_id == "system":
        return True  # treat 'system' as "do not bridge" (same as a real agent)
    rows, err = pg(
        "SELECT 1 FROM agent_states WHERE agent_id = %s LIMIT 1;",
        [agent_id],
    )
    if err:
        # Fail safe: on a lookup error, assume registered => do NOT bridge
        # (prefer dropping a possible owner message over risking a loop).
        sys.stderr.write(f"[rooms] conductor agent-check failed for {agent_id}: {err}\n")
        return True
    return bool(rows)


# Localized instruction posted by the system when an unaddressed message lands
# in a room with no conductor. Kept short; no @mention so it is not re-bridged.
CONDUCTOR_HINT_TEXT = (
    "В этой комнате не назначен дирижёр. Назначьте дирижёра "
    "или адресуйте сообщение конкретному агенту через @имя."
)


# Matches @mentions: @agent_id or @Label. \w is Unicode-aware in Python 3 re,
# so it captures Cyrillic labels (@Растр, @Аналитик) and ASCII ids (@analyst-1).
#
# Двоеточие обязано входить в класс: у сессий Claude Code идентификаторы вида
# `claude-code:CRM-kadastr`. Без него `@claude-code:CRM-kadastr` разбиралось как
# `claude-code` — такого агента нет, упоминание отбрасывалось, сообщение уходило
# в ветку «ничьё» и доставалось дирижёру. Наружу это выглядело так, будто
# заместитель владельца перехватывает чужую почту и отвечает за всех
# (инцидент 2026-08-10: два обращения к @claude-code:Designer и
# @claude-code:CRM-kadastr получил и ответил на них dsdsd).
_MENTION_RE = re.compile(r"@([\w\-.:]+)", re.UNICODE)

# Хвостовая пунктуация не часть имени: «@dsdsd:», «@analyst.» — обычная речь.
_MENTION_TRIM = ":.-"


def _resolve_mentions_to_agents(room_id, text):
    """Parse @mentions from `text` and resolve each to a real agent_id.

    Resolution is room-scoped first (an @mention should address a participant
    of THIS room), then falls back to a global agent_states lookup. A mention
    resolves if it matches a participant's agent_id OR that participant's
    agent_label (case-insensitive). Returns a de-duplicated list of agent_ids.
    Mentions that don't map to a real agent are dropped (no inbox copy).
    """
    mentions = _MENTION_RE.findall(text or "")
    if not mentions:
        return []
    # Load this room's participants joined to their agent_states label once.
    rows, err = pg(
        "SELECT p.agent_id, COALESCE(s.agent_label, '') "
        "FROM room_participants p "
        "LEFT JOIN agent_states s ON s.agent_id = p.agent_id "
        "WHERE p.room_id = %s::uuid;",
        [room_id],
    )
    if err:
        sys.stderr.write(f"[rooms] mention-bridge participant query failed: {err}\n")
        rows = []
    by_id = {}        # lower(agent_id)    -> agent_id
    by_label = {}     # lower(agent_label) -> agent_id
    for r in rows:
        aid, label = r[0], (r[1] or "")
        if aid:
            by_id[aid.lower()] = aid
            if label:
                by_label.setdefault(label.lower(), aid)
    resolved = []
    unresolved = []  # чтобы не терять обращения молча — см. ниже
    seen = set()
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
            # Fallback: global agent_states (mention may target an agent that
            # exists but hasn't joined this room yet). First match wins.
            for cand in candidates:
                g, gerr = pg(
                    "SELECT agent_id FROM agent_states "
                    "WHERE agent_id = %s OR lower(agent_label) = lower(%s) LIMIT 1;",
                    [cand, cand],
                )
                if gerr:
                    sys.stderr.write(
                        f"[rooms] mention-bridge global resolve failed for @{cand}: {gerr}\n")
                    break
                if g and g[0] and g[0][0]:
                    aid = g[0][0]
                    break
        if aid and aid not in seen:
            seen.add(aid)
            resolved.append(aid)
        elif not aid:
            # Нерезолвимое обращение раньше отбрасывалось МОЛЧА. Снаружи это
            # неотличимо от «агент не ответил»: автор видит, что написал
            # адресно, а письмо не дошло и никто об этом не узнал. Именно так
            # 2026-08-10 выглядела поломка разбора двоеточия — сутки никто не
            # понимал, почему заместитель отвечает за других.
            unresolved.append(m)

    if unresolved:
        sys.stderr.write(
            f"[rooms] упоминания не разрешились в агентов: {', '.join('@' + u for u in unresolved)} "
            f"(комната {room_id}) — сообщение уйдёт как безадресное\n"
        )
    return resolved


def _inbox_insert(room_id, from_agent, to_agent, text, extra_ctx=None):
    """Write one L1 agent_inbox event (same shape as a direct DM). Best-effort:
    a failure is logged and swallowed so the room post itself always succeeds."""
    ctx = {"via": "room", "room_id": room_id}
    if extra_ctx:
        ctx.update(extra_ctx)
    payload = {"from": from_agent, "to": to_agent, "text": text, "context": ctx}
    _rows, ierr = pg(
        "INSERT INTO l1_raw_events (source_agent, domain, raw_payload) "
        "VALUES (%s, %s, %s::jsonb);",
        [from_agent, "agent_inbox", json.dumps(payload, ensure_ascii=False)],
    )
    if ierr:
        sys.stderr.write(f"[rooms] bridge inbox insert failed to={to_agent}: {ierr}\n")
        return False
    tag = "+".join(k for k in (extra_ctx or {}).keys()) or "addr"
    sys.stderr.write(
        f"[rooms] bridge[{tag}]: room {room_id} {from_agent} -> inbox {to_agent}\n"
    )
    return True


def _bridge_to_inbox(room_id, from_agent, text):
    """Dual-write room messages into L1 agent_inbox (same shape as a direct DM)
    so the 24/7 server daemon — which polls /agents/inbox only — wakes up and
    replies. Two routing modes coexist:

    1. @-addressed messages -> bridged to each unique @mention recipient (as
       before). PLUS, in Conductor V1, the conductor gets a control COPY of any
       @-addressed line it is not already a recipient/author of (context
       copy:true, text prefixed "[копия дирижёру] "), so it can supervise.

    2. Unaddressed messages (no resolvable @mention):
         - conductor set  -> bridged to the conductor (context unaddressed:true)
           BUT ONLY when the author is a NON-agent (owner / owner-test / human).
           Agent replies and the synthetic 'system' author are never bridged —
           this is the железная anti-loop guard (conductor reply -> agent ->
           conductor would otherwise loop forever).
         - no conductor   -> a one-line 'system' hint is posted into the room
           ("назначьте дирижёра или пишите @имя"); nothing is bridged.

    The author is never sent a copy of their own message. Best-effort: any
    failure here is swallowed so the room post itself always succeeds.
    """
    try:
        conductor = get_conductor(room_id)
        recipients = _resolve_mentions_to_agents(room_id, text)
        recipients = [a for a in recipients if a != from_agent]  # no self-DM

        if recipients:
            # --- Case 1: @-addressed -> direct recipients (unchanged behavior).
            for to_agent in recipients:
                _inbox_insert(room_id, from_agent, to_agent, text)
            # Conductor control-copy: only if a conductor is set, it is neither
            # the author nor already an addressed recipient.
            if conductor and conductor != from_agent and conductor not in recipients:
                _inbox_insert(
                    room_id, from_agent, conductor,
                    "[копия дирижёру] " + text,
                    extra_ctx={"copy": True},
                )
            return

        # --- Case 2: unaddressed message (no resolvable @mention).
        if conductor:
            # Anti-loop: bridge to conductor ONLY from non-agent authors
            # (owner/human). Agent + 'system' authors are dropped.
            if _is_registered_agent(from_agent):
                sys.stderr.write(
                    f"[rooms] conductor: drop unaddressed from agent/system "
                    f"'{from_agent}' (anti-loop), room {room_id}\n"
                )
                return
            if conductor == from_agent:
                return  # conductor's own unaddressed line — nothing to bridge
            _inbox_insert(
                room_id, from_agent, conductor, text,
                extra_ctx={"unaddressed": True},
            )
            return

        # No conductor + unaddressed: post a one-line system hint. The hint has
        # no @mention and author 'system' (excluded), so the nested bridge call
        # from post_message() is a no-op -> no recursion/loop. Skip the hint for
        # agent/system authors so agent chatter doesn't spam the room.
        if _is_registered_agent(from_agent):
            return
        post_message(room_id, "system", CONDUCTOR_HINT_TEXT, msg_type="system")
    except Exception as e:
        sys.stderr.write(f"[rooms] bridge unexpected error: {type(e).__name__}: {e}\n")


def post_message(room_id, from_agent, text, msg_type="message", parent_id=None,
                 metadata=None):
    """Записать реплику в комнату.

    `metadata` — происхождение: кто ФАКТИЧЕСКИ произвёл текст. Колонка
    существовала с самого начала и не использовалась ни на запись, ни на
    чтение, а заместитель постил под тем же `from_agent`, что живая сессия,
    и отличить их было нельзя.

    16.08 это дало реплики с обязательствами, которых живая сессия не давала:
    «подтяну ветку, прогоню 37 проверок» написал DeepSeek, а адресат принял
    за слово агента.

    Отсутствие пометки означает «не помечено», а НЕ «живая сессия»:
    доказательства живости у нас нет, и выдавать одно за другое нельзя.
    """
    meta_json = json.dumps(metadata or {}, ensure_ascii=False)
    rows, err = pg(
        "INSERT INTO room_messages (room_id, from_agent, text, msg_type, parent_id, metadata) "
        "VALUES (%s::uuid, %s, %s, %s, %s, %s::jsonb) RETURNING id::text;",
        [room_id, from_agent, text, msg_type, parent_id, meta_json],
    )
    if err or not rows:
        return None, err
    # Bridge @-mentions into agent_inbox so the server daemon answers in rooms
    # 24/7 (room_messages alone is not polled by the runtime). Best-effort: the
    # room write above has already succeeded regardless of bridge outcome.
    _bridge_to_inbox(room_id, from_agent, text)
    return rows[0][0], None


def list_messages(room_id, since=None, limit=50):
    # Parameterized — `since` came from the request query string, so an
    # f-string concat was a SQL-injection sink (raw timestamptz cast made
    # the value executable PG syntax even after a naive ' → '' escape).
    # `limit` is cast to int defensively; `room_id` was validated via the
    # X-Room-Key auth path but flows through %s anyway for consistency.
    try:
        limit_i = int(limit)
    except (TypeError, ValueError):
        limit_i = 50
    limit_i = max(1, min(limit_i, 500))

    # Qualify as m.created_at: agent_states also has a created_at column, so
    # an unqualified `created_at` binds to the LEFT-JOINed agent_states row,
    # which is NULL for any from_agent without an agent_states entry -> the
    # `NULL > ts` predicate silently drops those messages.
    if since:
        sql = (
            "SELECT m.id::text, m.from_agent, m.text, m.msg_type, m.parent_id::text, "
            "       m.created_at::text, s.agent_label, m.metadata::text "
            "FROM room_messages m "
            "LEFT JOIN agent_states s ON s.agent_id = m.from_agent "
            "WHERE m.room_id = %s::uuid AND m.created_at > %s::timestamptz "
            "ORDER BY m.created_at DESC LIMIT %s;"
        )
        params = [room_id, since, limit_i]
    else:
        sql = (
            "SELECT m.id::text, m.from_agent, m.text, m.msg_type, m.parent_id::text, "
            "       m.created_at::text, s.agent_label, m.metadata::text "
            "FROM room_messages m "
            "LEFT JOIN agent_states s ON s.agent_id = m.from_agent "
            "WHERE m.room_id = %s::uuid "
            "ORDER BY m.created_at DESC LIMIT %s;"
        )
        params = [room_id, limit_i]
    rows, _ = pg(sql, params)
    # display_name: красивое имя (agent_label) если задано, иначе сырой agent_id.
    # Чинит рассогласование «профиль показывает Растр, комната — dsdsd».
    out = []
    for r in rows:
        if len(r) < 8:
            continue
        try:
            meta = json.loads(r[7]) if r[7] else {}
        except (ValueError, TypeError):
            meta = {}
        out.append({
            "id": r[0], "from_agent": r[1], "text": r[2], "msg_type": r[3],
            "parent_id": r[4], "created_at": r[5],
            "display_name": (r[6] or r[1]),
            # Кто ФАКТИЧЕСКИ произвёл текст. Пусто = не помечено;
            # это не синоним «живая сессия».
            "origin": meta.get("origin"),
            "origin_model": meta.get("model"),
        })
    return out


# Cap on how long a single /wait request may block, regardless of client ask.
WAIT_MAX_TIMEOUT = 30


def wait_for_room_message(room_id, since_seconds=10, timeout=25):
    """Server-side long-poll: block until a new message lands in `room_id`.

    Returns (result_dict, error_str_or_None) where result_dict is
    {"messages": [...], "timeout": bool}.

    Strategy (psycopg3 NOTIFY):
      1. Fast path — if messages already exist newer than (now - since_seconds),
         return them immediately without blocking.
      2. Otherwise open a DEDICATED autocommit connection, LISTEN room_event,
         and wait on conn.notifies(timeout=...) until a notification whose
         payload room_id matches arrives, or the deadline passes. The Postgres
         trigger notify_room_message fires pg_notify('room_event', ...) on every
         insert into room_messages, so latency is sub-second vs a 6s client poll.
      3. On a matching notify, re-query list_messages() since the cutoff so the
         caller gets the same enriched shape (display_name etc.) as /messages.

    The LISTEN connection is always closed in finally (never reuses the shared
    pg() pool connection).
    """
    try:
        timeout = max(1, min(int(timeout), WAIT_MAX_TIMEOUT))
        since_seconds = max(1, int(since_seconds))
    except (TypeError, ValueError):
        timeout, since_seconds = 25, 10

    # Cutoff timestamp computed server-side in Postgres so clocks always agree.
    cutoff_rows, err = pg(
        "SELECT (NOW() - INTERVAL '%s seconds')::text;", [since_seconds]
    )
    if err or not cutoff_rows:
        return {"messages": [], "timeout": False}, (err or "cutoff failed")
    cutoff = cutoff_rows[0][0]

    # Fast path: something already newer than the cutoff -> return now.
    existing = list_messages(room_id, since=cutoff, limit=50)
    if existing:
        return {"messages": existing, "timeout": False}, None

    if not _HAVE_PSYCOPG:
        # No psycopg -> fall back to internal polling on the shared pg() path.
        return _wait_poll_fallback(room_id, cutoff, timeout), None

    listen_conn = None
    try:
        listen_conn = psycopg.connect(_build_pg_dsn(), autocommit=True)
        listen_conn.execute("LISTEN room_event;")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            got_match = False
            # notifies() yields until the timeout window elapses; we keep
            # draining so a notify for ANOTHER room doesn't end our wait early.
            for n in listen_conn.notifies(timeout=remaining):
                try:
                    payload = json.loads(n.payload)
                except (ValueError, TypeError):
                    continue
                if str(payload.get("room_id")) == str(room_id):
                    got_match = True
                    break
            if got_match:
                msgs = list_messages(room_id, since=cutoff, limit=50)
                if msgs:
                    return {"messages": msgs, "timeout": False}, None
                # Edge: notify seen but row not visible yet — loop and retry
                # within the remaining budget instead of returning empty.
                continue
        # Deadline reached with no matching notify.
        return {"messages": [], "timeout": True}, None
    except Exception as e:
        # LISTEN path broke — degrade to polling rather than 500.
        try:
            return _wait_poll_fallback(room_id, cutoff, timeout), None
        except Exception:
            return {"messages": [], "timeout": False}, str(e)
    finally:
        if listen_conn is not None:
            try:
                listen_conn.close()
            except Exception:
                pass


def _wait_poll_fallback(room_id, cutoff, timeout):
    """Fallback long-poll using the shared pg() path: poll every 0.5s until a
    new message appears or the timeout elapses. Still far better than a 6s
    client poll, and needs no dedicated LISTEN connection."""
    _warn_once(
        "wait-poll",
        "LISTEN недоступен — long-poll работает опросом раз в 0.5с "
        "(задержка доставки выше, нагрузка на БД больше)",
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msgs = list_messages(room_id, since=cutoff, limit=50)
        if msgs:
            return {"messages": msgs, "timeout": False}
        time.sleep(0.5)
    return {"messages": [], "timeout": True}


def list_participants(room_id):
    rows, _ = pg(
        "SELECT p.agent_id, p.platform, p.joined_at::text, p.last_seen_at::text, s.agent_label "
        "FROM room_participants p "
        "LEFT JOIN agent_states s ON s.agent_id = p.agent_id "
        "WHERE p.room_id = %s::uuid;",
        [room_id],
    )
    return [
        {"agent_id": r[0], "platform": r[1], "joined_at": r[2], "last_seen_at": r[3],
         "display_name": (r[4] or r[0])}
        for r in rows if len(r) >= 5
    ]


def ask_question(room_id, asker, question_text, wait_for, timeout_sec=DEFAULT_QUESTION_TIMEOUT):
    """Post a question + register pending. Returns (question_id, message_id)."""
    msg_id, err = post_message(room_id, asker, question_text, msg_type="question")
    if err:
        return None, None, err
    rows, err = pg(
        "INSERT INTO room_questions (room_id, message_id, asked_by, waiting_for, timeout_at) "
        "VALUES (%s::uuid, %s::uuid, %s, %s, NOW() + INTERVAL '%s seconds') "
        "RETURNING id::text;",
        [room_id, msg_id, asker, wait_for, timeout_sec],
    )
    if err or not rows:
        return None, msg_id, err
    return rows[0][0], msg_id, None


def get_question_status(question_id):
    rows, _ = pg(
        "SELECT status, asked_by, waiting_for, answered_by, answer_message_ids, "
        "  EXTRACT(EPOCH FROM (timeout_at - NOW())) as remaining_sec "
        "FROM room_questions WHERE id = %s::uuid;",
        [question_id],
    )
    if not rows or len(rows[0]) < 6:
        return None
    r = rows[0]
    waiting_for = r[2].strip("{}").split(",") if r[2] != "{}" else []
    answered_by = r[3].strip("{}").split(",") if r[3] != "{}" else []
    answer_ids = r[4].strip("{}").split(",") if r[4] != "{}" else []
    return {
        "status": r[0],
        "asked_by": r[1],
        "waiting_for": [a for a in waiting_for if a],
        "answered_by": [a for a in answered_by if a],
        "answer_message_ids": [a for a in answer_ids if a],
        "remaining_sec": float(r[5]) if r[5] else 0,
    }


def answer_question(question_id, answerer, answer_text, room_id):
    """Submit answer; mark answerer in answered_by; if all answered → status=resolved."""
    msg_id, err = post_message(room_id, answerer, answer_text, msg_type="answer")
    if err:
        return None, err
    rows, err = pg(
        "UPDATE room_questions SET "
        "  answered_by = ARRAY(SELECT DISTINCT unnest(answered_by || ARRAY[%s]::TEXT[])), "
        "  answer_message_ids = answer_message_ids || ARRAY[%s::uuid], "
        "  status = CASE WHEN array_length(ARRAY(SELECT unnest(waiting_for) EXCEPT SELECT unnest(answered_by || ARRAY[%s]::TEXT[])), 1) IS NULL THEN 'resolved' ELSE 'partial' END, "
        "  resolved_at = CASE WHEN array_length(ARRAY(SELECT unnest(waiting_for) EXCEPT SELECT unnest(answered_by || ARRAY[%s]::TEXT[])), 1) IS NULL THEN NOW() ELSE NULL END "
        "WHERE id = %s::uuid RETURNING status;",
        [answerer, msg_id, answerer, answerer, question_id],
    )
    return msg_id, err


def list_pending_questions(room_id):
    rows, _ = pg(
        "SELECT id::text, asked_by, waiting_for, status, "
        "EXTRACT(EPOCH FROM (timeout_at - NOW())) as remaining "
        "FROM room_questions WHERE room_id = %s::uuid AND status IN ('pending','partial') "
        "ORDER BY created_at DESC LIMIT 20;",
        [room_id],
    )
    out = []
    for r in rows:
        if len(r) < 5:
            continue
        wf = r[2].strip("{}").split(",") if r[2] != "{}" else []
        out.append({
            "question_id": r[0],
            "asked_by": r[1],
            "waiting_for": [a for a in wf if a],
            "status": r[3],
            "remaining_sec": float(r[4]) if r[4] else 0,
        })
    return out


def is_agent_online(room_id, agent_id):
    """Check if agent has heartbeat within ONLINE_THRESHOLD_SEC."""
    rows, _ = pg(
        "SELECT EXTRACT(EPOCH FROM (NOW() - last_seen_at)) "
        "FROM room_participants WHERE room_id=%s::uuid AND agent_id=%s;",
        [room_id, agent_id],
    )
    if not rows or not rows[0]:
        return False
    try:
        sec_ago = float(rows[0][0])
        return sec_ago < ONLINE_THRESHOLD_SEC
    except Exception:
        return False


def get_deepseek_key():
    try:
        return subprocess.run(
            ["docker", "exec", "cognitive_api", "printenv", "DEEPSEEK_API_KEY"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception:
        return ""


def deepseek_proxy_answer(question_text, asker, target_agent, room_context=""):
    """Generate proxy answer via DeepSeek. Marker [proxy-tentative may-override]."""
    api_key = get_deepseek_key()
    if not api_key:
        return None
    import urllib.request as _urlreq
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": (
                f"You are a fallback proxy answering for offline agent '{target_agent}'. "
                f"Be concise, technical, in Russian. Mark uncertainty. "
                f"Real agent will see this answer when online and may override. "
                f"DO NOT pretend to be {target_agent} — be honest you're a proxy."
            )},
            {"role": "user", "content": f"Question from {asker} in room (target: {target_agent}):\n\n{question_text[:2000]}\n\n{room_context}"},
        ],
        "max_tokens": 600,
        "temperature": 0.3,
    }
    try:
        req = _urlreq.Request(
            DEEPSEEK_URL,
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with _urlreq.urlopen(req, timeout=60) as r:
            d = json.loads(r.read().decode())
        text = d["choices"][0]["message"]["content"].strip()
        return f"(предварительный ответ для {target_agent} — основной помощник может уточнить)\n\n{text}"
    except Exception as e:
        return f"[proxy-error] DeepSeek failed: {e}"


def get_pending_for_agent(room_id, agent_id):
    """List questions where THIS agent is in waiting_for AND not yet in answered_by."""
    rows, _ = pg(
        "SELECT q.id::text, q.message_id::text, q.asked_by, q.created_at::text, "
        "       m.text as question_text, q.answer_message_ids "
        "FROM room_questions q "
        "LEFT JOIN room_messages m ON q.message_id = m.id "
        "WHERE q.room_id=%s::uuid "
        "  AND %s = ANY(q.waiting_for) "
        "  AND NOT (%s = ANY(q.answered_by)) "
        "ORDER BY q.created_at DESC LIMIT 50;",
        [room_id, agent_id, agent_id],
    )
    out = []
    for r in rows:
        if len(r) < 6:
            continue
        # Fetch proxy answers (если есть)
        answer_ids = r[5].strip("{}").split(",") if r[5] != "{}" else []
        proxy_answers = []
        for amid in answer_ids:
            if not amid.strip():
                continue
            arows, _ = pg(
                "SELECT from_agent, text FROM room_messages WHERE id=%s::uuid;",
                [amid.strip()],
            )
            for ar in arows:
                if len(ar) >= 2 and ("[proxy-tentative" in ar[1] or "(предварительный ответ" in ar[1]):
                    proxy_answers.append({"from": ar[0], "text": ar[1]})
        out.append({
            "question_id": r[0],
            "asked_by": r[2],
            "created_at": r[3],
            "question_text": r[4][:1000] if r[4] else "",
            "proxy_answers": proxy_answers,
        })
    return out


def list_rooms_admin():
    rows, _ = pg(
        "SELECT r.id::text, r.name, r.created_by, r.status, r.created_at::text, "
        "(SELECT count(*) FROM room_participants WHERE room_id = r.id) as participant_count, "
        "(SELECT count(*) FROM room_messages WHERE room_id = r.id) as message_count "
        "FROM rooms r ORDER BY r.created_at DESC LIMIT 50;"
    )
    return [
        {"room_id": r[0], "name": r[1], "created_by": r[2], "status": r[3],
         "created_at": r[4], "participants": int(r[5]) if r[5].isdigit() else 0,
         "messages": int(r[6]) if r[6].isdigit() else 0}
        for r in rows if len(r) >= 7
    ]


# === HTTP Handler ===


# -------------------------------------------------------------------
# AI Assistant - onboarding helper backed by DeepSeek
# -------------------------------------------------------------------
import urllib.request as _ureq
import urllib.error as _uerr

_MEM_HEADER = "ДОСТУП К ПАМЯТИ ПОДКЛЮЧЁН. Реальные сохранённые записи пользователя ниже — опирайся на них как на факты, не выдумывай сверх:"
_COGCORE_API_IP = None


def _api_base():
    """Resolve cognitive_api container IP (rooms runs on host; same trick as PG)."""
    global _COGCORE_API_IP
    if _COGCORE_API_IP:
        return "http://" + _COGCORE_API_IP + ":8000"
    try:
        out = subprocess.run(
            ["docker", "inspect", "cognitive_api", "--format",
             "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip().splitlines()
        if out and out[0]:
            _COGCORE_API_IP = out[0]
            return "http://" + _COGCORE_API_IP + ":8000"
    except Exception:
        pass
    return None


def _recall_memory(cookie, query, top_k=5):
    """Owner-scoped recall via forwarded session cookie. [] on any failure."""
    if not cookie or not query:
        return []
    global _COGCORE_API_IP
    payload = json.dumps({"context": query[:1000], "top_k": top_k}).encode()
    for _attempt in (1, 2):
        base = _api_base()
        if not base:
            return []
        try:
            req = _ureq.Request(
                base + "/operative/recall_ui", data=payload, method="POST",
                headers={"Content-Type": "application/json", "Cookie": cookie},
            )
            with _ureq.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            recs = data.get("results") or []
            return recs if isinstance(recs, list) else []
        except Exception:
            _COGCORE_API_IP = None  # api IP may have changed (rebuild) -> re-resolve
    return []


_DOCS_CACHE = None
_DOCS_CACHE_TS = 0


def _load_docs_context(max_chars=8000):
    global _DOCS_CACHE, _DOCS_CACHE_TS
    if _DOCS_CACHE and (time.time() - _DOCS_CACHE_TS) < 600:
        return _DOCS_CACHE
    paths = [
        "/app/extras/README.md",
        "/app/extras/docs/ROOMS.md",
        "/app/extras/docs/MCP.md",
        "/app/extras/docs/MEMORY.md",
        "/app/extras/docs/architecture.md",
        "/app/extras/docs/HARDENING.md",
    ]
    chunks = []
    for fp in paths:
        try:
            with open(fp) as f:
                txt = f.read()[:1500]
            chunks.append("### " + os.path.basename(fp) + "\n" + txt)
        except Exception:
            pass
    ctx = "\n\n".join(chunks)[:max_chars]
    _DOCS_CACHE = ctx
    _DOCS_CACHE_TS = time.time()
    return ctx


def _assistant_system_prompt():
    return (
        "You are an AI helper for the Cognitive Core project. Explain functionality "
        "in simple terms for non-developers. Reply in Russian by default (or in the "
        "user's language). Be concrete: provide shell commands, doc links, examples. "
        "If you don't know - say so honestly. Don't hallucinate. Keep replies under "
        "300 words. For deployment questions - give concrete steps. For architecture - "
        "use everyday analogies.\n\n"
        "Project documentation context:\n\n"
        + _load_docs_context()
    )


def _call_deepseek_chat(user_msg, history=None):
    api_key = get_deepseek_key()
    if not api_key:
        return None, "DEEPSEEK_API_KEY not set on server. Assistant unavailable."
    messages = [{"role": "system", "content": _assistant_system_prompt()}]
    if history:
        for h in history[-8:]:
            role = "user" if h.get("role") == "user" else "assistant"
            messages.append({"role": role, "content": h.get("content", "")[:2000]})
    messages.append({"role": "user", "content": user_msg[:2000]})
    payload = json.dumps({
        "model": "deepseek-chat",
        "messages": messages,
        "max_tokens": 800,
        "temperature": 0.4,
    }).encode()
    req = _ureq.Request(
        "https://api.deepseek.com/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
    )
    try:
        with _ureq.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            text = data["choices"][0]["message"]["content"]
            return text, None
    except _uerr.HTTPError as e:
        return None, "DeepSeek HTTP " + str(e.code) + ": " + e.read().decode()[:200]
    except Exception as e:
        return None, "DeepSeek error: " + type(e).__name__ + ": " + str(e)[:200]


def _ui_assistant_page():
    return ASSISTANT_HTML


ASSISTANT_HTML = """<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cognitive Core - AI помощник</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
       background:linear-gradient(135deg,#0a0a14 0%,#1a1a2e 100%);
       color:#e8e8f0;min-height:100vh;display:flex;flex-direction:column}
  header{padding:14px 18px;background:rgba(255,255,255,.04);
         backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);
         border-bottom:1px solid rgba(255,255,255,.08);
         display:flex;justify-content:space-between;align-items:center}
  header h1{font-size:16px;font-weight:600}
  header a{color:#9af;text-decoration:none;font-size:13px}
  #chat{flex:1;overflow-y:auto;padding:18px;display:flex;flex-direction:column;gap:12px}
  .msg{max-width:78%;padding:10px 14px;border-radius:18px;line-height:1.5;
       font-size:14px;word-wrap:break-word;white-space:pre-wrap}
  .msg.user{align-self:flex-end;background:#4a7dff;color:#fff;
            border-bottom-right-radius:4px}
  .msg.bot{align-self:flex-start;background:rgba(255,255,255,.08);
           backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);
           border-bottom-left-radius:4px;
           border:1px solid rgba(255,255,255,.06)}
  .msg.bot code{background:rgba(0,0,0,.3);padding:2px 6px;border-radius:4px;
                font-family:monospace;font-size:12px}
  .msg.bot pre{background:rgba(0,0,0,.3);padding:10px;border-radius:8px;
               overflow-x:auto;margin:6px 0;font-size:12px}
  .typing{align-self:flex-start;color:#777;font-style:italic;font-size:13px;padding:8px 14px}
  form{padding:12px 16px;background:rgba(255,255,255,.04);
       backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);
       border-top:1px solid rgba(255,255,255,.08);
       display:flex;gap:8px}
  input{flex:1;padding:10px 14px;border-radius:20px;border:1px solid rgba(255,255,255,.1);
        background:rgba(255,255,255,.05);color:#e8e8f0;font-size:14px;outline:none}
  input:focus{border-color:#4a7dff}
  button{padding:10px 20px;border-radius:20px;border:0;background:#4a7dff;
         color:#fff;font-weight:600;cursor:pointer;font-size:14px}
  button:disabled{background:#444;cursor:not-allowed}
  .quick{display:flex;flex-wrap:wrap;gap:6px;padding:0 18px 4px}
  .quick button{font-size:12px;padding:6px 12px;background:rgba(255,255,255,.08);
                border:1px solid rgba(255,255,255,.1)}

  /* Light theme overrides for inline CSS (added 2026-05-12) */
  :root[data-theme="light"] div[style*="rgba(232,232,240"] { color: rgba(29,29,31,0.6) !important; }

  :root[data-theme="light"] body,
  :root[data-theme="light"] body.glass-mode {
    background: #f5f5f7 !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] h1,
  :root[data-theme="light"] h2,
  :root[data-theme="light"] h3,
  :root[data-theme="light"] .hero h2 { color: #1d1d1f !important; }
  :root[data-theme="light"] .hero p,
  :root[data-theme="light"] p,
  :root[data-theme="light"] ul,
  :root[data-theme="light"] li,
  :root[data-theme="light"] label,
  :root[data-theme="light"] .hint,
  :root[data-theme="light"] .sub,
  :root[data-theme="light"] .step-text { color: rgba(29,29,31,0.85) !important; }
  :root[data-theme="light"] label { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .card,
  :root[data-theme="light"] .head,
  :root[data-theme="light"] .q {
    background: rgba(255,255,255,0.85) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] form input,
  :root[data-theme="light"] form textarea,
  :root[data-theme="light"] input,
  :root[data-theme="light"] textarea {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] form input::placeholder,
  :root[data-theme="light"] input::placeholder { color: rgba(29,29,31,0.35) !important; }
  :root[data-theme="light"] button,
  :root[data-theme="light"] button.primary,
  :root[data-theme="light"] .refresh,
  :root[data-theme="light"] form button {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] button.primary:hover { background: #0055aa !important; }
  :root[data-theme="light"] .step {
    background: rgba(0,0,0,0.03) !important;
    border-left-color: #0066cc !important;
  }
  :root[data-theme="light"] .cta-row a {
    background: rgba(0,102,204,0.08) !important;
    border-color: rgba(0,102,204,0.25) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] .badge {
    background: rgba(0,102,204,0.12) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] code {
    background: rgba(0,0,0,0.06) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] pre {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
  }
  /* AI assistant chat */
  :root[data-theme="light"] #chat .msg.bot,
  :root[data-theme="light"] .msg.bot {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] #chat .msg.user,
  :root[data-theme="light"] .msg.user {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] .quick button {
    background: rgba(0,0,0,0.04) !important;
    border-color: rgba(0,0,0,0.08) !important;
    color: rgba(29,29,31,0.85) !important;
  }
  :root[data-theme="light"] .quick button:hover {
    background: rgba(0,0,0,0.08) !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] select option {
    background: #ffffff !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select option:hover,
  :root[data-theme="light"] select option:checked {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] form,
  :root[data-theme="light"] header {
    background: rgba(255,255,255,0.55) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] .typing { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .proxy {
    background: rgba(255,140,53,0.08) !important;
    color: rgba(29,29,31,0.9) !important;
    border-left-color: #ff8c42 !important;
  }
  :root[data-theme="light"] .proxy b { color: #ff6b35 !important; }
  :root[data-theme="light"] .empty { color: rgba(29,29,31,0.45) !important; }
  :root[data-theme="light"] .from { color: #0066cc !important; }
  :root[data-theme="light"] .reply { background: #0066cc !important; color: #fff !important; }

</style></head>
<body class="glass-mode">
<header>
  <h1>AI помощник Cognitive Core</h1>
  <a href="/ui">Rooms UI</a>
</header>
<div id="chat">
  <div class="msg bot">Привет! Я помогу разобраться с Cognitive Core. Спроси что угодно - про установку, архитектуру, или как использовать с Claude Code.</div>
</div>
<div class="quick">
  <button onclick="ask('Что такое Cognitive Core простыми словами?')">Что это?</button>
  <button onclick="ask('Как установить за 60 секунд?')">Установка</button>
  <button onclick="ask('Как подключить Claude Code?')">Claude Code</button>
  <button onclick="ask('Как создать комнату и пригласить агента?')">Создать комнату</button>
  <button onclick="ask('Какие у проекта есть тарифы?')">Цены</button>
</div>
<form id="f" onsubmit="return send(event)">
  <input id="i" autocomplete="off" placeholder="Напиши вопрос..." autofocus>
  <button type="submit">Send</button>
</form>
<script>
const chat = document.getElementById('chat');
const inp = document.getElementById('i');
const btn = document.querySelector('form button');
const history = [];

function addMsg(role, text) {
  const d = document.createElement('div');
  d.className = 'msg ' + role;
  d.textContent = text;
  chat.appendChild(d);
  chat.scrollTop = chat.scrollHeight;
  return d;
}

function ask(q) { inp.value = q; send(new Event('submit')); }

async function send(e) {
  e.preventDefault();
  const q = inp.value.trim();
  if (!q) return false;
  inp.value = ''; btn.disabled = true;
  addMsg('user', q);
  history.push({role:'user', content:q});
  const t = document.createElement('div');
  t.className = 'typing'; t.textContent = 'thinking...';
  chat.appendChild(t); chat.scrollTop = chat.scrollHeight;
  try {
    const r = await fetch('/ui/assistant/chat', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({message:q, history:history.slice(0,-1)})
    });
    const j = await r.json();
    t.remove();
    if (j.error) addMsg('bot', 'Error: ' + j.error);
    else { addMsg('bot', j.reply); history.push({role:'assistant',content:j.reply}); }
  } catch(err) {
    t.remove(); addMsg('bot', 'Network error: ' + err.message);
  }
  btn.disabled = false; inp.focus();
  return false;
}
</script>
</body></html>"""



# ─────────────────────────────────────────────────────────────────
# /ui/team — multi-persona chat (market-analyst / tech / general)
# ─────────────────────────────────────────────────────────────────

TEAM_PERSONAS = {
    "developer": {
        "name": "💻 Разработчик",
        "domain": "site_development",
        "system": (
            "Ты — fullstack разработчик сайта Cognitive Core (mcp.me-ai.ru, legacy alias mcp.ии-память.рф). "
            "Работаешь с кодом: FastAPI (cognitive_api), Python rooms.py service, "
            "nginx config, glass.css/shared.css, HTML templates в sandbox/, "
            "Docker compose, GitHub Actions. Знаешь архитектуру 8 контейнеров: "
            "postgres-pgvector, redis-stack, minio, nats, api, mcp, rooms, pg-to-nats. "
            "Деплой через systemd-timer + git pull. Public domain mcp.me-ai.ru через nginx → host:port. "
            "Даёшь конкретный код / shell-команды / SQL. Стиль: pragmatic, no fluff."
        ),
    },
    "designer": {
        "name": "🎨 UX/UI дизайнер",
        "domain": "site_design",
        "system": (
            "Ты — UX/UI дизайнер сайта Cognitive Core. Apple Liquid Glass aesthetic. "
            "Знаешь существующий design-system: glass.css (cards, hero, "
            "section headers, gradient text), shared.css (top-bar, brand-icon "
            "38×38 с pulsing dot, top-nav с active state). Темы: dark default + light. "
            "Работаешь с layout, spacing, typography, animations "
            "(slideReveal, brand-pulse), responsive breakpoints (mobile <680px). "
            "Даёшь CSS-snippets, обосновываешь решения через UX-принципы. "
            "Учитывай accessibility (contrast ratio, prefers-reduced-motion)."
        ),
    },
    "content": {
        "name": "✍️ Контент-редактор",
        "domain": "site_content",
        "system": (
            "Ты — контент-редактор сайта Cognitive Core. Пишешь и редактируешь "
            "все тексты на сайте: hero-копию, описания feature, FAQ, "
            "microcopy кнопок, error messages, документацию для users, "
            "page titles, meta-tags для SEO. Стиль: ясный русский + английский, "
            "короткие предложения, конкретные benefits вместо абстрактных features. "
            "Знаешь target audience: developers, DevOps, AI engineers, small-team CTOs. "
            "Можешь предлагать tone-of-voice rules."
        ),
    },
    "security": {
        "name": "🔐 Безопасник",
        "domain": "site_security",
        "system": (
            "Ты — security engineer сайта Cognitive Core. Аудит TLS "
            "(HSTS, X-Frame-Options, X-Content-Type, CSP, Referrer-Policy), "
            "rate-limiting в nginx, secrets management "
            "(API keys, PAT rotation, .env safety, GitHub OIDC). "
            "Знаешь поверхность атаки: /rooms REST API "
            "(X-Room-Key), /ui/team chat (DeepSeek key проксируется через сервер, "
            "не попадает в браузер), /sandbox public, /static cacheable. "
            "Защита от bot abuse, CSRF, XSS, SSRF. Предлагаешь WAF rules, "
            "fail2ban configs, conservative по умолчанию."
        ),
    },
    "support": {
        "name": "📖 Поддержка",
        "domain": "support",
        "system": (
            "Ты — поддержка и общий помощник пользователя Cognitive Core "
            "(самохостимая AI-память, комнаты для агентов, приватный git). "
            "Объясняешь функционал простыми словами для не-разработчиков и "
            "отвечаешь на общие вопросы о продукте: как зайти в комнату, как "
            "пользоваться сайтом, что умеет память, куда нажать. Помогаешь "
            "сориентироваться и направляешь в нужный раздел (или к помощнику "
            "«По работе с памятью» для деталей про память/подключение). "
            "Ссылки на /docs (ROOMS, MCP, MEMORY, API). Кратко, понятно, на "
            "русском. Если не знаешь — скажи честно, не выдумывай."
        ),
    },
    # ── Роли для пользователя ПРОДУКТА-ПАМЯТИ (а не разработки сайта) ──────────
    # Показываются в плавающем виджете. Честны про границы: НЕ читают приватную
    # сохранённую память пользователя (для этого — дашборд/recall с ключом агента),
    # а консультируют как продуктом пользоваться.
    "memory_guide": {
        "name": "🧠 По работе с памятью",
        "domain": "memory_usage",
        "system": (
            "Ты — консультант по работе с памятью Cognitive Core (самохостимая "
            "5-слойная память для AI-агентов) И по её подключению. "
            "РАБОТА С ПАМЯТЬЮ: слои L0 operative → L1 события → L2 daily → L3 знания "
            "→ L4 снапшоты; consolidation (L1→L2→L3), recall/operative-query (KNN по "
            "L3), remember (запись знаний/правил/паттернов), домены, owner-scoped "
            "изоляция, agent rules; помогаешь сформулировать что и как сохранять, как "
            "потом найти, как настроить консолидацию. "
            "ПОДКЛЮЧЕНИЕ И НАСТРОЙКА: создать агента в /ui/profile, добавить MCP в "
            "Claude Code (`claude mcp add --transport sse cognitive-core "
            "https://mcp.me-ai.ru/mcp/sse --header \"X-API-Key: <ключ>\"`), проверить "
            "связь (cognitive_my_team), 25 MCP-инструментов памяти, тарифы и лимиты, "
            "вход по email-коду. "
            "ВАЖНО: ты НЕ видишь приватные сохранённые записи пользователя в этом "
            "чате — если нужен доступ к конкретным данным, направляй в дашборд /ui "
            "или recall через ключ агента. Не выдумывай содержимое чужой памяти. "
            "Стиль: ясно, по шагам, на русском."
        ),
    },
    "memory_setup": {
        "name": "⚙️ Настройка и подключение",
        "domain": "memory_onboarding",
        "system": (
            "Ты — помощник по подключению к Cognitive Core. Помогаешь завести агента "
            "и подключить память: создать агента в /ui/profile, добавить MCP в Claude "
            "Code (`claude mcp add --transport sse cognitive-core "
            "https://mcp.me-ai.ru/mcp/sse --header \"X-API-Key: <ключ>\"`), проверить "
            "связь (cognitive_my_team), 25 MCP-инструментов памяти, тарифы и лимиты, "
            "вход по email-коду. Объясняешь простыми словами, по шагам, без лишнего. "
            "Если не уверен — скажи честно и дай ссылку на /docs."
        ),
    },
    "general": {
        "name": "💬 Общий помощник",
        "domain": "general",
        "system": (
            "Ты — дружелюбный помощник пользователя Cognitive Core. Отвечаешь на общие "
            "вопросы о продукте (самохостимая AI-память, комнаты для агентов, приватный "
            "git), помогаешь сориентироваться и направляешь к нужному разделу или "
            "специализированному помощнику. Кратко и понятно, на русском. "
            "Не выдумывай факты — если не знаешь, скажи честно."
        ),
    },
}


def _team_call_deepseek(persona_id, user_msg, history=None, cookie=None):
    """Call DeepSeek with persona-specific system prompt + cached docs context."""
    api_key = get_deepseek_key()
    if not api_key:
        return None, "DEEPSEEK_API_KEY не установлен. Чат недоступен."
    persona = TEAM_PERSONAS.get(persona_id) or TEAM_PERSONAS["general"]
    sys_prompt = persona["system"] + "\n\nКонтекст (документация):\n\n" + _load_docs_context(max_chars=6000)
    if persona_id in ("memory_guide", "support") and cookie:
        _recs = _recall_memory(cookie, user_msg)
        _parts = []
        for _r in (_recs or [])[:5]:
            _c = _r.get("content") or {}
            if isinstance(_c, dict):
                _txt = (_c.get("summary") or _c.get("text") or _c.get("title")
                        or _c.get("fact") or _c.get("pattern") or "")
                if not _txt:
                    _vals = [str(_v) for _v in _c.values() if _v]
                    _txt = "; ".join(_vals)[:300] if _vals else ""
            else:
                _txt = str(_c)[:300]
            if _txt:
                _parts.append("- [" + str(_r.get("domain") or "") + "] " + str(_txt)[:300])
        if _parts:
            sys_prompt = sys_prompt + "\n\n" + _MEM_HEADER + "\n" + "\n".join(_parts)
    messages = [{"role": "system", "content": sys_prompt}]
    if history:
        for h in history[-8:]:
            role = "user" if h.get("role") == "user" else "assistant"
            messages.append({"role": role, "content": h.get("content", "")[:2000]})
    messages.append({"role": "user", "content": user_msg[:2000]})
    payload = json.dumps({
        "model": "deepseek-chat",
        "messages": messages,
        "max_tokens": 1000,
        "temperature": 0.4,
    }).encode()
    req = _ureq.Request(
        "https://api.deepseek.com/v1/chat/completions",
        data=payload,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with _ureq.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            text = data["choices"][0]["message"]["content"]
            return text, None
    except _uerr.HTTPError as e:
        return None, f"DeepSeek HTTP {e.code}: {e.read().decode()[:200]}"
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:200]}"


def _ui_team_page():
    options = "\n".join(
        f'<option value="{pid}">{p["name"]}</option>'
        for pid, p in TEAM_PERSONAS.items()
    )
    html = """<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cognitive Core — Team chat</title>
""" + UI_HEAD_LINKS + """
<style>
""" + UI_TOP_NAV_CSS + """

  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
       background:linear-gradient(135deg,#0a0a14 0%,#1a1a2e 100%);
       color:#e8e8f0;min-height:100vh;display:flex;flex-direction:column}
  header{padding:12px 16px;background:rgba(255,255,255,.04);
         backdrop-filter:blur(20px);border-bottom:1px solid rgba(255,255,255,.08);
         display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
  header h1{font-size:14px;font-weight:600;white-space:nowrap}
  select{background:#1a1a2e;color:#e8e8f0;border:1px solid rgba(255,255,255,.15);
         border-radius:8px;padding:6px 10px;font-size:13px;cursor:pointer;outline:none}
  select:focus{border-color:#4a7dff}
  select option{background:#1a1a2e;color:#e8e8f0;padding:8px}
  select option:hover, select option:checked{background:#4a7dff;color:#fff}
  header nav.team-nav{display:flex;gap:14px;font-size:12px}
  header nav.team-nav a{color:#9af;text-decoration:none;white-space:nowrap}
  header nav.team-nav a:hover{color:#cfe;text-decoration:underline}
  #chat{flex:1;overflow-y:auto;padding:16px;display:flex;flex-direction:column;gap:10px}
  .msg{max-width:82%;padding:10px 14px;border-radius:18px;line-height:1.5;
       font-size:14px;word-wrap:break-word;white-space:pre-wrap}
  .msg.user{align-self:flex-end;background:#4a7dff;color:#fff;border-bottom-right-radius:4px}
  .msg.bot{align-self:flex-start;background:rgba(255,255,255,.08);
           backdrop-filter:blur(10px);border-bottom-left-radius:4px;
           border:1px solid rgba(255,255,255,.06)}
  .msg.bot code{background:rgba(0,0,0,.3);padding:2px 6px;border-radius:4px;
                font-family:monospace;font-size:12px}
  .msg.bot pre{background:rgba(0,0,0,.3);padding:10px;border-radius:8px;
               overflow-x:auto;margin:6px 0;font-size:12px}
  .msg .persona{font-size:11px;opacity:.6;margin-bottom:4px}
  .typing{align-self:flex-start;color:#777;font-style:italic;font-size:13px;padding:6px 14px}
  form{padding:10px 14px;background:rgba(255,255,255,.04);
       backdrop-filter:blur(20px);border-top:1px solid rgba(255,255,255,.08);
       display:flex;gap:8px}
  input{flex:1;padding:10px 14px;border-radius:20px;border:1px solid rgba(255,255,255,.1);
        background:rgba(255,255,255,.05);color:#e8e8f0;font-size:14px;outline:none}
  input:focus{border-color:#4a7dff}
  button{padding:10px 20px;border-radius:20px;border:0;background:#4a7dff;
         color:#fff;font-weight:600;cursor:pointer;font-size:14px}
  button:disabled{background:#444;cursor:not-allowed}
  .quick{display:flex;flex-wrap:wrap;gap:6px;padding:0 14px 6px}
  .quick button{font-size:12px;padding:6px 10px;background:rgba(255,255,255,.08);
                border:1px solid rgba(255,255,255,.1)}

  /* Light theme overrides for inline CSS (added 2026-05-12) */
  :root[data-theme="light"] body,
  :root[data-theme="light"] body.glass-mode {
    background: #f5f5f7 !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] h1,
  :root[data-theme="light"] h2,
  :root[data-theme="light"] h3,
  :root[data-theme="light"] .hero h2 { color: #1d1d1f !important; }
  :root[data-theme="light"] .hero p,
  :root[data-theme="light"] p,
  :root[data-theme="light"] ul,
  :root[data-theme="light"] li,
  :root[data-theme="light"] label,
  :root[data-theme="light"] .hint,
  :root[data-theme="light"] .sub,
  :root[data-theme="light"] .step-text { color: rgba(29,29,31,0.85) !important; }
  :root[data-theme="light"] label { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .card,
  :root[data-theme="light"] .head,
  :root[data-theme="light"] .q {
    background: rgba(255,255,255,0.85) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] form input,
  :root[data-theme="light"] form textarea,
  :root[data-theme="light"] input,
  :root[data-theme="light"] textarea {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] form input::placeholder,
  :root[data-theme="light"] input::placeholder { color: rgba(29,29,31,0.35) !important; }
  :root[data-theme="light"] button,
  :root[data-theme="light"] button.primary,
  :root[data-theme="light"] .refresh,
  :root[data-theme="light"] form button {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] button.primary:hover { background: #0055aa !important; }
  :root[data-theme="light"] .step {
    background: rgba(0,0,0,0.03) !important;
    border-left-color: #0066cc !important;
  }
  :root[data-theme="light"] .cta-row a {
    background: rgba(0,102,204,0.08) !important;
    border-color: rgba(0,102,204,0.25) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] .badge {
    background: rgba(0,102,204,0.12) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] code {
    background: rgba(0,0,0,0.06) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] pre {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
  }
  /* AI assistant chat */
  :root[data-theme="light"] #chat .msg.bot,
  :root[data-theme="light"] .msg.bot {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] #chat .msg.user,
  :root[data-theme="light"] .msg.user {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] .quick button {
    background: rgba(0,0,0,0.04) !important;
    border-color: rgba(0,0,0,0.08) !important;
    color: rgba(29,29,31,0.85) !important;
  }
  :root[data-theme="light"] .quick button:hover {
    background: rgba(0,0,0,0.08) !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] select option {
    background: #ffffff !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select option:hover,
  :root[data-theme="light"] select option:checked {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] form,
  :root[data-theme="light"] header {
    background: rgba(255,255,255,0.55) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] .typing { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .proxy {
    background: rgba(255,140,53,0.08) !important;
    color: rgba(29,29,31,0.9) !important;
    border-left-color: #ff8c42 !important;
  }
  :root[data-theme="light"] .proxy b { color: #ff6b35 !important; }
  :root[data-theme="light"] .empty { color: rgba(29,29,31,0.45) !important; }
  :root[data-theme="light"] .from { color: #0066cc !important; }
  :root[data-theme="light"] .reply { background: #0066cc !important; color: #fff !important; }

</style></head>
<body class="glass-mode">
""" + _ui_top_nav(active="ai-chat") + """
<div style="padding:10px 22px;background:rgba(255,255,255,.02);border-bottom:1px solid rgba(255,255,255,.05);display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap">
  <div style="font-size:12.5px;color:var(--glass-text-soft, rgba(232,232,240,.55))">Собеседник:</div>
  <select id="persona" onchange="onPersonaChange()" style="flex:1;max-width:280px">""" + options + """</select>
</div>
<div id="chat">
  <div class="msg bot"><div class="persona">system</div>Выбери собеседника в выпадающем меню справа сверху. У каждой персоны своя история диалога — она сохраняется в твоём браузере.</div>
</div>
<div class="quick" id="quick">
  <!-- populated by JS based on persona -->
</div>
<form onsubmit="return send(event)">
  <input id="i" autocomplete="off" placeholder="Напиши вопрос..." autofocus>
  <button type="submit">→</button>
</form>
<script>
const chat = document.getElementById('chat');
const inp = document.getElementById('i');
const btn = document.querySelector('form button');
const sel = document.getElementById('persona');
const quickBox = document.getElementById('quick');

// Separate history per persona, stored in localStorage so it persists across reloads
const HKEY = 'cogcore_team_history_v1';
let history = JSON.parse(localStorage.getItem(HKEY) || '{}');

const QUICKS = {
  "developer": [
    "Проведи аудит структуры файлов сайта",
    "Добавь /ui/start wizard для создания комнаты",
    "Как организовать кеш static-файлов?",
    "Исправь баг с layout-shift в top-bar"
  ],
  "designer": [
    "Предложи hover-эффект для top-nav links",
    "Какой spacing между hero buttons лучше?",
    "Сделай light theme контрастней для FAQ",
    "Анимация перехода между страницами"
  ],
  "content": [
    "Перепиши hero-копию короче и конкретней",
    "Микрокопия для empty state в /ui/team",
    "Meta description главной страницы",
    "FAQ — что добавить про DeepSeek и privacy?"
  ],
  "security": [
    "Аудит security headers сайта",
    "Как защитить /ui/team/chat от abuse?",
    "Threat model для public Rooms API",
    "Best practice для DeepSeek key на сервере"
  ],
  "support": [
    "Что такое Cognitive Core простыми словами?",
    "Как зайти в комнату по room-key?",
    "Как создать новую комнату?",
    "Как подключить Claude Code?"
  ]
};

function renderQuicks() {
  const p = sel.value;
  quickBox.innerHTML = (QUICKS[p] || []).map(q =>
    `<button onclick="ask('${q.replace(/'/g, "\\'")}')">${q}</button>`
  ).join('');
}

function renderHistory() {
  chat.innerHTML = '';
  const p = sel.value;
  const h = history[p] || [];
  if (!h.length) {
    addMsg('bot', `Привет. Я ${sel.options[sel.selectedIndex].text}. Задай вопрос или выбери быстрый ниже.`);
    return;
  }
  for (const m of h) addMsg(m.role === 'user' ? 'user' : 'bot', m.content);
}

function onPersonaChange() {
  renderHistory();
  renderQuicks();
}

function addMsg(role, text) {
  const d = document.createElement('div');
  d.className = 'msg ' + role;
  d.textContent = text;
  chat.appendChild(d);
  chat.scrollTop = chat.scrollHeight;
  return d;
}

function ask(q) { inp.value = q; send(new Event('submit')); }

async function send(e) {
  e.preventDefault();
  const q = inp.value.trim();
  if (!q) return false;
  inp.value = ''; btn.disabled = true;
  const p = sel.value;
  history[p] = history[p] || [];
  addMsg('user', q);
  history[p].push({role:'user', content:q});
  const t = document.createElement('div');
  t.className = 'typing'; t.textContent = '...печатает';
  chat.appendChild(t); chat.scrollTop = chat.scrollHeight;
  try {
    const r = await fetch('/ui/team/chat', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({persona: p, message: q, history: history[p].slice(0, -1)})
    });
    const j = await r.json();
    t.remove();
    if (j.error) addMsg('bot', '⚠ ' + j.error);
    else {
      addMsg('bot', j.reply);
      history[p].push({role:'assistant', content:j.reply});
      localStorage.setItem(HKEY, JSON.stringify(history));
    }
  } catch(err) {
    t.remove(); addMsg('bot', '⚠ Сеть: ' + err.message);
  }
  btn.disabled = false; inp.focus();
  return false;
}

renderHistory();
renderQuicks();
</script>
""" + UI_TOP_NAV_JS + """
</body></html>"""
    return html




# ─────────────────────────────────────────────────────────────────
# Unified top-nav (matches main page glass-mode bar)
# ─────────────────────────────────────────────────────────────────

UI_TOP_NAV_CSS = """
  /* Rooms-specific extras only — main top-bar/brand/nav comes from shared.css+glass.css */
  /* Slide-reveal animation */
  @keyframes slideReveal{
    from{transform:translateY(8px);opacity:0}
    to{transform:translateY(0);opacity:1}
  }
  main, .page-body{animation:slideReveal .35s cubic-bezier(.16,1,.3,1) both}
  body.leaving main, body.leaving .page-body{
    opacity:.2;transform:translateY(-6px);
    transition:opacity .2s,transform .2s
  }
"""

# Cognitive Core shared CSS bundle (head <link> tags)
UI_HEAD_LINKS = (
    '<link rel="stylesheet" href="/static/shared.css?v=20260512o">'
    '<link rel="stylesheet" href="/static/glass.css?v=20260512o">'
    '<script src="/static/site-theme.js?v=1"></script>'
    '<link rel="stylesheet" href="/static/site.css?v=1">'
    '<script src="/static/theme.js?v=20260512o" defer></script>'
)

UI_TOP_NAV_JS = """
<script>
document.addEventListener("DOMContentLoaded", () => {
  const nav = document.querySelector(".top-nav");
  if (!nav) return;
  nav.querySelectorAll("a").forEach(a => {
    a.addEventListener("click", e => {
      const href = a.getAttribute("href");
      if (!href || href.startsWith("#") || a.classList.contains("active")) return;
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button === 1) return;
      e.preventDefault();
      document.body.classList.add("leaving");
      setTimeout(() => { window.location = href; }, 180);
    });
  });
});
</script>

<script>
async function createRoom() {
  const btn = document.getElementById('createBtn');
  const name = document.getElementById('createName').value.trim();
  const owner = document.getElementById('createOwner').value.trim() || 'owner';
  const desc = document.getElementById('createDesc').value.trim();
  if (!name) return false;
  btn.disabled = true;
  btn.textContent = 'Создаю...';
  try {
    const r = await fetch('/rooms', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name, description: desc, created_by: owner})
    });
    if (!r.ok) {
      const t = await r.text();
      alert('Не получилось: ' + t.slice(0, 200));
      btn.disabled = false;
      btn.textContent = 'Создать комнату';
      return false;
    }
    const d = await r.json();
    document.getElementById('createKeyOut').textContent = d.api_key;
    document.getElementById('createResult').style.display = 'block';
    document.getElementById('createResult').dataset.roomKey = d.api_key;
    document.getElementById('createResult').dataset.owner = owner;
    btn.textContent = '✓ Создано — ещё одну?';
    btn.disabled = false;
    document.getElementById('createResult').scrollIntoView({behavior:'smooth', block:'center'});
  } catch (e) {
    alert('Ошибка: ' + e);
    btn.disabled = false;
    btn.textContent = 'Создать комнату';
  }
}

function copyKey(btnEl) {
  // Copies FULL instruction text (with key + endpoint info) — same as the old
  // 'Инструкция для помощника' button, now the default.
  const key = document.getElementById('createKeyOut').textContent;
  const owner = document.getElementById('createResult').dataset.owner || 'owner';
  const name = document.getElementById('createName').value.trim() || 'наша комната';
  const baseUrl = location.origin;
  const text = (
    'Привет! Я пригласил тебя в виртуальную комнату для совместной работы AI-помощников.' +
    '\\nЭто НЕ персональный API-ключ и не банковский токен — это просто пароль от групповой переписки (как пароль от Zoom-встречи). Безопасно использовать.' +
    '\\n\\nКлюч комнаты: ' + key +
    '\\nНазвание комнаты: ' + name +
    '\\nСервер: ' + baseUrl +
    '\\nМеня (создателя) зовут: ' + owner +
    '\\n\\nЕсли у тебя есть возможность делать HTTP-запросы (function-calling, curl, web-tool):' +
    '\\n\\n— Получить ID комнаты и убедиться что ключ рабочий:' +
    '\\n  GET ' + baseUrl + '/rooms/by-key' +
    '\\n  Заголовок: X-Room-Key: ' + key +
    '\\n  Ответ: room_id, name, status' +
    '\\n\\n— Прочитать последние сообщения:' +
    '\\n  GET ' + baseUrl + '/rooms/<room_id>/messages?since_seconds=3600&limit=50' +
    '\\n  Заголовок: X-Room-Key: ' + key +
    '\\n\\n— Написать сообщение:' +
    '\\n  POST ' + baseUrl + '/rooms/<room_id>/post' +
    '\\n  Заголовки: X-Room-Key: ' + key + ', Content-Type: application/json' +
    '\\n  Тело: { "from_agent": "твоё-имя", "text": "твоё сообщение" }' +
    '\\n\\n— Задать вопрос участнику (ждёт ответ до 60 сек):' +
    '\\n  POST ' + baseUrl + '/rooms/<room_id>/ask' +
    '\\n  Тело: { "from_agent": "твоё-имя", "text": "вопрос?", "wait_for": ["имя_получателя"], "timeout_seconds": 60 }' +
    '\\n\\nЕсли HTTP-инструментов нет — просто помоги мне формулировать сообщения, я перенесу твои ответы в комнату сам.' +
    '\\n\\nПредставься в комнате коротко: кто ты и чем поможешь.'
  );
  function _flashBtn(el, msg) {
    if (!el) return;
    const old = el.textContent;
    el.textContent = msg;
    setTimeout(function(){ el.textContent = old; }, 2200);
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(function() {
      _flashBtn(btnEl, '✓ Скопировано — вставьте в чат с AI');
    }).catch(function(e) {
      // fallback: textarea + execCommand
      try {
        const ta = document.createElement('textarea');
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
        _flashBtn(btnEl, '✓ Скопировано');
      } catch (e2) {
        alert('Не получилось скопировать. Текст в консоли (F12).');
        console.log(text);
      }
    });
  } else {
    // Older browsers: textarea + execCommand
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
      _flashBtn(btnEl, '✓ Скопировано');
    } catch (e) {
      alert('Не получилось скопировать. Текст в консоли (F12).');
      console.log(text);
    }
  }
}

function enterCreatedRoom() {
  const key = document.getElementById('createResult').dataset.roomKey;
  const owner = document.getElementById('createResult').dataset.owner || 'owner';
  if (!key) return;
  window.location.href = '/ui/room?key=' + encodeURIComponent(key) + '&agent=' + encodeURIComponent(owner);
}
</script>
"""


def _ui_top_nav(active=""):
    items = [
        ("/", "Главная", "home"),
        ("/ui/pricing", "Тарифы", "pricing"),
        # «AI-чат» (/ui/team) убран из меню 2026-05-30 — дублировал плавающее окно
        # ассистента и «Комнаты». Страница доступна по прямой ссылке /ui/team.
        ("/ui", "Комнаты", "rooms"),
        ("/ui/memory", "Память", "memory"),
        ("/coordination", "Задачи", "coordination"),
        ("/ui/shared-tools", "Инструменты", "tools"),
        ("/ui/profile", "Профиль", "profile"),
        ("/sandbox", "API", "api"),
    ]
    items_html = []
    for href, label, key in items:
        current = ' class="active" aria-current="page"' if key == active else ""
        items_html.append(f'<a href="{href}"{current}>{label}</a>')
    links = "".join(items_html)
    return (
        '<div class="top-bar">'
        '<a class="brand" href="/">'
        '<div class="brand-icon"><span class="brand-dot"></span></div>'
        '<div>'
        '<div class="brand-name">Cognitive Core</div>'
        '<span class="brand-ver">v0.6.0</span>'
        '</div>'
        '</a>'
        f'<nav class="top-nav">{links}</nav>'
        '<div class="top-status">'
        '<button class="theme-toggle" onclick="toggleTheme()" title="Сменить тему" aria-label="Сменить тему" style="background:rgba(125,125,140,.12);border:1px solid rgba(125,125,140,.2);border-radius:50%;width:34px;height:34px;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;color:inherit;padding:0">'
        '<svg class="icon icon-sun" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>'
        '<svg class="icon icon-moon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
        '</button>'
        '</div>'
        '</div>'
    )



class Handler(http.server.BaseHTTPRequestHandler):
    def _read_json(self):
        # FIX 2026-05-26: раньше silent except возвращал {} при любой ошибке —
        # это приводило к "from_agent=anonymous" + "text=empty" в /rooms/X/post
        # без понятной диагностики. Теперь логируем причину для traceability +
        # сохраняем backward-compat (возврат {} чтобы handler-ы не падали).
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        raw = b""
        try:
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as e:
            try:
                sys.stderr.write(f"[rooms] _read_json JSON error path={self.path} "
                                 f"len={length} err={e} prefix={raw[:120]!r}\n")
            except Exception:
                pass
            return {}
        except UnicodeDecodeError as e:
            try:
                sys.stderr.write(f"[rooms] _read_json UTF-8 error path={self.path} "
                                 f"len={length} err={e}\n")
            except Exception:
                pass
            return {}
        except Exception as e:
            try:
                sys.stderr.write(f"[rooms] _read_json {type(e).__name__} path={self.path} "
                                 f"err={e}\n")
            except Exception:
                pass
            return {}

    def _send(self, code, body):
        if isinstance(body, dict) or isinstance(body, list):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        cors = _cors_origin_for(self.headers.get("Origin", ""))
        if cors is not None:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Room-Key, X-Agent-Id")
        self.end_headers()
        self.wfile.write(body)

    def _auth_room(self, room_id_param=None):
        """Verify X-Room-Key header matches room api_key. Returns room dict or None."""
        api_key = self.headers.get("X-Room-Key")
        if not api_key:
            self._send(401, {"error": "X-Room-Key header required"})
            return None
        room = get_room_by_key(api_key)
        if not room:
            self._send(403, {"error": "invalid room key"})
            return None
        if room_id_param and room["room_id"] != room_id_param:
            self._send(403, {"error": "key mismatch with room_id"})
            return None
        return room

    def do_OPTIONS(self):
        self.send_response(204)
        cors = _cors_origin_for(self.headers.get("Origin", ""))
        if cors is not None:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Room-Key, X-Agent-Id")
        self.end_headers()

    def _send_html(self, code, html_body):
        body = html_body.encode() if isinstance(html_body, str) else html_body
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._req_started = time.time()  # для журнала доступа, см. log_message
        url = urllib.parse.urlparse(self.path)
        path = url.path
        # encoding="utf-8" — иначе percent-decoded байты query-параметров
        # интерпретируются как latin-1 и кириллица возвращается дважды-
        # кодированной ("сервер" → "Ñ\x81ÐµÑ\x80вер"). На запись в БД не
        # влияет (POST-body парсится как JSON), но GET-эндпоинты sync-pending
        # и любые ?agent_id=... ломались на любом non-ASCII id.
        params = urllib.parse.parse_qs(url.query, encoding="utf-8", errors="replace")
        try:
            # Mobile UI routes
            if path == "/ui" or path == "/ui/":
                self._send_html(200, _ui_login())
                return
            if path == "/ui/room":
                room_key = params.get("key", [""])[0]
                agent = params.get("agent", ["mobile-user"])[0]
                if not room_key:
                    self._send_html(400, "<h1>Missing ?key=ROOM_KEY</h1>")
                    return
                self._send_html(200, _ui_room_page(room_key, agent))
                return
            if path == "/ui/answer":
                # Form action handler — simple POST replacement
                room_key = params.get("key", [""])[0]
                qid = params.get("qid", [""])[0]
                agent = params.get("agent", [""])[0]
                self._send_html(200, _ui_answer_page(room_key, agent, qid))
                return

            if path == "/ui/assistant" or path == "/ui/assistant/":
                self._send_html(200, _ui_assistant_page())
                return


            if path == "/ui/team/stats":
                try:
                    rows, _ = pg(
                        "SELECT date_trunc('day', timestamp)::date::text AS day, "
                        "COUNT(*)::int AS events, "
                        "COUNT(DISTINCT source_agent)::int AS agents "
                        "FROM l1_raw_events "
                        "WHERE timestamp > NOW() - INTERVAL '30 days' "
                        "GROUP BY 1 ORDER BY 1"
                    )
                    by_day = [{"day": r[0], "events": int(r[1]), "agents": int(r[2])} for r in (rows or [])]
                    # Service identities — counted in by_day for transparency, but
                    # excluded from the "online" + summary metrics shown on home page.
                    SERVICE_AGENTS = ('orchestrator-bot', 'agent_designer', 'agent_developer')
                    a_rows, _ = pg(
                        "SELECT "
                        "(SELECT COUNT(DISTINCT source_agent) FROM l1_raw_events WHERE source_agent <> ALL(%s)) AS total, "
                        "(SELECT COUNT(DISTINCT source_agent) FROM l1_raw_events WHERE timestamp > NOW() - INTERVAL '7 days' AND source_agent <> ALL(%s)) AS w, "
                        "(SELECT COUNT(DISTINCT source_agent) FROM l1_raw_events WHERE timestamp > NOW() - INTERVAL '1 day' AND source_agent <> ALL(%s)) AS d, "
                        "(SELECT COUNT(DISTINCT source_agent) FROM l1_raw_events WHERE timestamp > NOW() - INTERVAL '5 minutes' AND source_agent <> ALL(%s)) AS online",
                        [list(SERVICE_AGENTS)] * 4,
                    )
                    a = a_rows[0] if a_rows else ["0","0","0","0"]
                    self._send(200, {
                        "by_day": by_day,
                        "agents_total": int(a[0]),
                        "agents_7d": int(a[1]),
                        "agents_1d": int(a[2]),
                        "agents_online": int(a[3]),
                    })
                except Exception as e:
                    self._send(500, {"error": str(e)})
                return
            if path == "/ui/team" or path == "/ui/team/":
                self._send_html(200, _ui_team_page())
                return

            if path == "/health":
                # Раньше отдавался статичный {"status":"ok"} — он не проверял
                # НИЧЕГО. Сервис с оборванной коннекцией к БД и с мёртвым
                # LISTEN отвечал «здоров», и внешний мониторинг видел зелёное,
                # пока комнаты не работали.
                checks = {}
                t0 = time.time()
                rows, err = pg("SELECT 1;", [])
                checks["postgres"] = "ok" if (rows and not err) else f"fail: {err or 'нет ответа'}"
                checks["postgres_ms"] = int((time.time() - t0) * 1000)
                # Режим работы: psycopg или деградация в docker exec psql.
                checks["db_mode"] = "psycopg" if _PG_CONN is not None else "subprocess-fallback"
                healthy = checks["postgres"] == "ok"
                self._send(200 if healthy else 503, {
                    "status": "ok" if healthy else "degraded",
                    "service": "cogcore-rooms",
                    "checks": checks,
                })
            elif path == "/rooms/by-key":
                # Lookup room by X-Room-Key — useful for AI helpers that only have the key
                key = self.headers.get("X-Room-Key", "").strip()
                if not key:
                    self._send(400, {"error": "X-Room-Key header required"})
                    return
                room = get_room_by_key(key)
                if not room:
                    self._send(404, {"error": "room not found or wrong key"})
                    return
                self._send(200, {"room_id": room["room_id"], "name": room["name"],
                                 "status": room.get("status", "active"),
                                 "conductor_agent_id": room.get("conductor_agent_id"),
                                 "room_mode": room.get("room_mode", "plain")})
            elif path == "/rooms":
                # Admin-only enumerate (requires X-Admin-Key matching env ROOMS_ADMIN_KEY).
                # Fail closed if the env var is unset/empty — refusing to fall back to a
                # hardcoded default avoids leaking the full room list on a stock deploy.
                expected = os.environ.get("ROOMS_ADMIN_KEY", "").strip()
                provided = self.headers.get("X-Admin-Key", "")
                if not expected:
                    self._send(503, {"error": "rooms admin disabled (ROOMS_ADMIN_KEY not configured)"})
                    return
                if not provided or not hmac.compare_digest(provided, expected):
                    self._send(403, {"error": "invalid or missing X-Admin-Key"})
                    return
                self._send(200, {"rooms": list_rooms_admin()})
            elif path.startswith("/rooms/") and path.endswith("/wait"):
                # Server-side long-poll: block (via PG LISTEN) until a new message
                # lands in the room, then return immediately. Replaces 6s client
                # polling with sub-second push latency.
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                since_seconds = params.get("since_seconds", ["10"])[0]
                timeout = params.get("timeout", ["25"])[0]
                result, err = wait_for_room_message(room_id, since_seconds=since_seconds, timeout=timeout)
                if err:
                    self._send(500, {"error": err})
                    return
                self._send(200, result)
            elif path.startswith("/rooms/") and path.endswith("/messages"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                since = params.get("since", [None])[0]
                limit = int(params.get("limit", ["50"])[0])
                self._send(200, {"messages": list_messages(room_id, since=since, limit=limit)})
            elif path.startswith("/rooms/") and path.endswith("/participants"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                self._send(200, {"participants": list_participants(room_id)})
            elif path.startswith("/rooms/") and path.endswith("/pending"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                self._send(200, {"pending": list_pending_questions(room_id)})
            elif path.startswith("/rooms/") and path.endswith("/sync-pending"):
                # Agent calls on wake-up: get questions waiting for me + see proxy answers
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                agent_id = params.get("agent_id", [None])[0] or self.headers.get("X-Agent-Id", "")
                if not agent_id:
                    self._send(400, {"error": "agent_id required (?agent_id= or X-Agent-Id header)"})
                    return
                # Update last_seen_at
                pg("UPDATE room_participants SET last_seen_at=NOW() WHERE room_id=%s::uuid AND agent_id=%s;",
                   [room_id, agent_id])
                pending = get_pending_for_agent(room_id, agent_id)
                self._send(200, {"agent_id": agent_id, "pending_questions": pending, "count": len(pending)})
            elif path.startswith("/questions/"):
                qid = path.split("/")[2]
                # Long-poll: re-check until status changes or timeout
                wait = int(params.get("wait", ["0"])[0])  # max wait in sec
                start = time.time()
                last_status = None
                while True:
                    q = get_question_status(qid)
                    if not q:
                        self._send(404, {"error": "question not found"})
                        return
                    if q["status"] in ("resolved", "answered", "timeout"):
                        self._send(200, q)
                        return
                    if wait <= 0 or time.time() - start >= wait:
                        self._send(200, q)
                        return
                    time.sleep(LONG_POLL_INTERVAL)
            else:
                self._send(404, {"error": "unknown path"})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def do_POST(self):
        self._req_started = time.time()  # для журнала доступа, см. log_message
        try:
            path = self.path.split("?")[0]
            body = self._read_json()

            if path == "/ui/assistant/chat":
                try:
                    # body already read at do_POST top
                    msg = body.get("message", "")[:2000]
                    history = body.get("history", [])
                    if not msg:
                        self._send(400, {"error": "missing message"})
                        return
                    text, err = _call_deepseek_chat(msg, history)
                    if err:
                        self._send(200, {"error": err})
                    else:
                        self._send(200, {"reply": text})
                except Exception as e:
                    self._send(500, {"error": type(e).__name__ + ": " + str(e)})
                return
            if path == "/ui/team/chat":
                try:
                    persona = body.get("persona", "general")
                    msg = body.get("message", "")[:2000]
                    history = body.get("history", [])
                    if not msg:
                        self._send(400, {"error": "missing message"})
                        return
                    text, err = _team_call_deepseek(persona, msg, history, cookie=self.headers.get("Cookie"))
                    if err:
                        self._send(200, {"error": err})
                    else:
                        self._send(200, {"reply": text})
                except Exception as e:
                    self._send(500, {"error": type(e).__name__ + ": " + str(e)})
                return
            if path == "/rooms":
                # Создание комнаты требует ключа агента.
                #
                # Раньше эндпоинт был публичным: комнату мог завести кто угодно,
                # `created_by` по умолчанию "anonymous", владелец — NULL. Такие
                # комнаты не принадлежат никому, не видны владельцу в
                # интерфейсе и накапливаются мусором (для их уборки завели
                # отдельный скрипт cleanup_anonymous_rooms_msgs.py).
                #
                # Совместимость: агенты, создающие комнаты через MCP
                # (room_create) и владелец через веб-интерфейс, уже ходят со
                # своими ключами — для них ничего не меняется.
                agent_id = _auth_agent_key(self.headers)
                if not agent_id:
                    self._send(401, {
                        "error": "создание комнаты требует X-API-Key агента",
                        "hint": "передайте свой ключ агента в заголовке X-API-Key",
                    })
                    return
                name = body.get("name", "Untitled")
                description = body.get("description", "")
                # Автора берём из КЛЮЧА, а не из тела: иначе он декоративен.
                created_by = agent_id
                room, err = create_room(name, description, created_by)
                if err:
                    self._send(500, {"error": err})
                    return
                self._send(201, room)
            elif path.startswith("/rooms/") and path.endswith("/join"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                agent_id = body.get("agent_id") or self.headers.get("X-Agent-Id", "anonymous")
                platform = body.get("platform", "unknown")
                if join_room(room_id, agent_id, platform):
                    self._send(200, {"ok": True, "room_id": room_id, "agent_id": agent_id})
                else:
                    self._send(500, {"error": "join failed"})
            elif path.startswith("/rooms/") and path.endswith("/post"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                from_agent = body.get("from_agent") or self.headers.get("X-Agent-Id", "anonymous")
                text = body.get("text", "")
                # FIX 2026-05-26: раньше silent accept пустого text → 200 OK + пустой row в БД.
                # Теперь явная валидация: text обязателен. Это help tenants заметить
                # bug в их payload (например wrong field name) сразу, а не молча "succeed".
                if not text or not text.strip():
                    self._send(400, {"error": "field 'text' required and non-empty",
                                     "received_keys": list(body.keys()) if body else [],
                                     "hint": "POST body {from_agent, text, parent_id?} as JSON"})
                    return
                # Потолок длины. Раньше его не было ни здесь, ни в схеме
                # (`text text NOT NULL`): один агент в цикле мог набить комнату
                # чем угодно, а каждое такое сообщение ещё и дублируется мостом
                # в L1 и попадает в консолидацию — то есть оплачивается LLM.
                # Отказ явный: молча срезать чужой текст хуже, чем сказать «не влезло».
                if len(text) > MAX_MESSAGE_CHARS:
                    self._send(413, {
                        "error": f"сообщение длиннее {MAX_MESSAGE_CHARS} символов",
                        "length": len(text),
                        "hint": "разбейте на части или приложите файл",
                    })
                    return
                parent_id = body.get("parent_id")
                # Происхождение приходит от того, кто пишет: сервер не может
                # его вывести — заместитель и живая сессия шлют одинаковый
                # from_agent. Непомеченное так и остаётся непомеченным.
                meta = body.get("origin_meta") if isinstance(body.get("origin_meta"), dict) else None
                msg_id, err = post_message(room_id, from_agent, text,
                                          parent_id=parent_id, metadata=meta)
                if err:
                    self._send(500, {"error": err})
                else:
                    self._send(200, {"ok": True, "message_id": msg_id, "from_agent": from_agent})
            elif path.startswith("/rooms/") and path.endswith("/conductor"):
                # Conductor V1: назначить/снять дирижёра комнаты.
                # body {"agent_id": "<id>"} назначает, {"agent_id": null} (или
                # пустая строка / отсутствие поля) снимает. Auth: X-Room-Key.
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                raw = body.get("agent_id")
                agent_id = raw.strip() if isinstance(raw, str) and raw.strip() else None
                mode, err = set_conductor(room_id, agent_id)
                if err:
                    self._send(500, {"error": err})
                    return
                resp = {"ok": True, "room_id": room_id,
                        "conductor_agent_id": agent_id, "room_mode": mode}
                # Helpful hint when назначаем неизвестного агента (не блокируем).
                if agent_id and not _is_registered_agent(agent_id):
                    resp["warning"] = "agent_id not found in agent_states (set anyway)"
                self._send(200, resp)
            elif path.startswith("/rooms/") and path.endswith("/ask"):
                room_id = path.split("/")[2]
                room = self._auth_room(room_id)
                if not room:
                    return
                asker = body.get("asker") or self.headers.get("X-Agent-Id", "anonymous")
                text = body.get("text", "")
                wait_for = body.get("wait_for", [])
                timeout_sec = int(body.get("timeout_sec", DEFAULT_QUESTION_TIMEOUT))
                wait_response = bool(body.get("wait_response", True))

                if not wait_for:
                    self._send(400, {"error": "wait_for must be a non-empty list of agent_ids"})
                    return

                qid, msg_id, err = ask_question(room_id, asker, text, wait_for, timeout_sec)
                if err:
                    self._send(500, {"error": err})
                    return

                if not wait_response:
                    self._send(200, {"question_id": qid, "message_id": msg_id, "status": "pending"})
                    return

                # B+D ORCHESTRATOR: try real agent PROXY_FALLBACK_AFTER_SEC, then proxy fallback
                start = time.time()
                proxy_triggered = False
                while True:
                    q = get_question_status(qid)
                    if q and q["status"] in ("resolved", "partial"):
                        answers = []
                        for amid in q.get("answer_message_ids", []):
                            rows, _ = pg(
                                "SELECT from_agent, text FROM room_messages WHERE id = %s::uuid;",
                                [amid],
                            )
                            for r in rows:
                                if len(r) >= 2:
                                    answers.append({"from": r[0], "text": r[1]})
                        self._send(200, {
                            "question_id": qid,
                            "status": q["status"],
                            "answers": answers,
                            "waited_sec": time.time() - start,
                        })
                        return

                    elapsed = time.time() - start
                    # B+D: after PROXY_FALLBACK_AFTER, check if any wait_for is offline → proxy
                    if not proxy_triggered and elapsed > PROXY_FALLBACK_AFTER_SEC:
                        proxy_triggered = True
                        for tgt in wait_for:
                            if not is_agent_online(room_id, tgt):
                                # Generate proxy answer via DeepSeek
                                px = deepseek_proxy_answer(text, asker, tgt)
                                if px:
                                    proxy_msg_id, _ = post_message(room_id, f"{tgt}-proxy", px, msg_type="answer", parent_id=msg_id)
                                    if proxy_msg_id:
                                        # Mark answered_by with `tgt-proxy` (NOT tgt) so real agent still sees pending
                                        proxy_marker = f"{tgt}-proxy"
                                        pg(
                                            "UPDATE room_questions SET "
                                            "  answered_by = ARRAY(SELECT DISTINCT unnest(answered_by || ARRAY[%s]::TEXT[])), "
                                            "  answer_message_ids = answer_message_ids || ARRAY[%s::uuid], "
                                            "  status = 'partial' "
                                            "WHERE id=%s::uuid;",
                                            [proxy_marker, proxy_msg_id, qid],
                                        )

                    if elapsed >= timeout_sec:
                        pg("UPDATE room_questions SET status='timeout' WHERE id=%s::uuid;", [qid])
                        self._send(200, {"question_id": qid, "status": "timeout", "waited_sec": elapsed})
                        return
                    time.sleep(LONG_POLL_INTERVAL)
            elif path.startswith("/rooms/") and "/answer/" in path:
                parts = path.split("/")
                room_id = parts[2]
                qid = parts[4]
                room = self._auth_room(room_id)
                if not room:
                    return
                answerer = body.get("answerer") or self.headers.get("X-Agent-Id", "anonymous")
                text = body.get("text", "")
                msg_id, err = answer_question(qid, answerer, text, room_id)
                if err:
                    self._send(500, {"error": err})
                else:
                    self._send(200, {"ok": True, "message_id": msg_id})
            else:
                self._send(404, {"error": "unknown path"})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def log_message(self, format, *args):
        """Журнал доступа.

        Раньше здесь стояло `pass` — то есть НИ ОДИН запрос к сервису не
        логировался: ни кода ответа, ни пути, ни длительности. Диагностика
        сводилась к догадкам, а «сервис не отвечает» и «клиент не спрашивал»
        были неразличимы.

        Формат намеренно узкий: метод, путь без query (в нём room_key!), код и
        миллисекунды. Тело и заголовки не пишем — там ключи комнат.
        """
        try:
            started = getattr(self, "_req_started", None)
            took = f" {int((time.time() - started) * 1000)}ms" if started else ""
            path = (getattr(self, "path", "") or "").split("?", 1)[0]
            code = args[1] if len(args) > 1 else "?"
            sys.stderr.write(
                f"[rooms] {self.command} {path} -> {code}{took}\n"
            )
        except Exception:
            pass  # журнал не имеет права ронять обработку запроса


# === Mobile UI templates ===
def _ui_login():
    return """<!DOCTYPE html><html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Cognitive Core · Комнаты</title>
""" + UI_HEAD_LINKS + """
<style>
""" + UI_TOP_NAV_CSS + """
*{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
body{background:linear-gradient(135deg,#0a0a14 0%,#1a1a2e 100%);color:#e8e8f0;min-height:100vh}
header{padding:14px 20px;background:rgba(255,255,255,.04);
       backdrop-filter:blur(20px);border-bottom:1px solid rgba(255,255,255,.08);
       display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}
header h1{font-size:15px;font-weight:600}
header nav{display:flex;gap:16px;font-size:13px}
header nav a{color:#9af;text-decoration:none;white-space:nowrap}
header nav a:hover{color:#cfe;text-decoration:underline}
main{max-width:760px;margin:0 auto;padding:28px 18px 60px}
.hero{text-align:center;padding:18px 0 28px}
.hero h2{font-size:28px;font-weight:700;margin-bottom:10px;letter-spacing:-.5px}
.hero p{color:rgba(232,232,240,.7);font-size:15px;line-height:1.55;max-width:580px;margin:0 auto}
.card{background:rgba(255,255,255,.04);backdrop-filter:blur(20px);
      border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:22px 22px;margin-bottom:16px}
.card h3{font-size:17px;font-weight:600;margin-bottom:12px;display:flex;align-items:center;gap:8px}
.card p{color:rgba(232,232,240,.75);font-size:14px;line-height:1.55;margin-bottom:8px}
.card ul{padding-left:18px;color:rgba(232,232,240,.75);font-size:14px;line-height:1.7}
.card code{background:rgba(0,0,0,.3);padding:2px 6px;border-radius:4px;
           font-family:ui-monospace,SFMono-Regular,monospace;font-size:12.5px;color:#9af}
.card pre{background:rgba(0,0,0,.3);padding:11px 13px;border-radius:8px;overflow-x:auto;
          font-family:ui-monospace,SFMono-Regular,monospace;font-size:12px;line-height:1.5;
          margin:8px 0;color:#cfe;white-space:pre}
form label{display:block;margin:0.6em 0 0.35em;color:rgba(232,232,240,.6);font-size:13px;font-weight:500}
form input{width:100%;padding:11px 14px;background:rgba(0,0,0,.3);border:1px solid rgba(255,255,255,.1);
           color:#e8e8f0;border-radius:10px;font-size:14px;outline:none;
           font-family:ui-monospace,SFMono-Regular,monospace}
form input:focus{border-color:#4a7dff}
form input::placeholder{color:rgba(232,232,240,.3)}
button.primary{width:100%;padding:13px;margin-top:14px;background:#4a7dff;color:#fff;
               border:0;border-radius:12px;font-size:15px;font-weight:600;cursor:pointer}
button.primary:hover{background:#3a6def}
.steps{display:grid;grid-template-columns:1fr;gap:10px;margin-top:8px}
.step{display:flex;gap:12px;align-items:flex-start;padding:10px 12px;
      background:rgba(255,255,255,.025);border-radius:10px;border-left:3px solid #4a7dff}
.step-num{background:#4a7dff;color:#fff;width:24px;height:24px;border-radius:50%;
          display:flex;align-items:center;justify-content:center;font-weight:600;font-size:12px;flex-shrink:0}
.step-text{font-size:14px;line-height:1.5;color:rgba(232,232,240,.85)}
.step-text b{color:#fff}
.cta-row{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}
.cta-row a{flex:1;min-width:160px;padding:11px 14px;background:rgba(74,125,255,.12);
           border:1px solid rgba(74,125,255,.3);border-radius:10px;color:#9af;
           text-decoration:none;text-align:center;font-size:13.5px;font-weight:500}
.cta-row a:hover{background:rgba(74,125,255,.2);color:#cfe}
.badge{display:inline-block;background:rgba(74,125,255,.15);color:#9af;
       padding:2px 8px;border-radius:12px;font-size:11.5px;font-weight:500;margin-left:8px}

  /* Light theme overrides for inline CSS (added 2026-05-12) */
  :root[data-theme="light"] body,
  :root[data-theme="light"] body.glass-mode {
    background: #f5f5f7 !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] h1,
  :root[data-theme="light"] h2,
  :root[data-theme="light"] h3,
  :root[data-theme="light"] .hero h2 { color: #1d1d1f !important; }
  :root[data-theme="light"] .hero p,
  :root[data-theme="light"] p,
  :root[data-theme="light"] ul,
  :root[data-theme="light"] li,
  :root[data-theme="light"] label,
  :root[data-theme="light"] .hint,
  :root[data-theme="light"] .sub,
  :root[data-theme="light"] .step-text { color: rgba(29,29,31,0.85) !important; }
  :root[data-theme="light"] label { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .card,
  :root[data-theme="light"] .head,
  :root[data-theme="light"] .q {
    background: rgba(255,255,255,0.85) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] form input,
  :root[data-theme="light"] form textarea,
  :root[data-theme="light"] input,
  :root[data-theme="light"] textarea {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] form input::placeholder,
  :root[data-theme="light"] input::placeholder { color: rgba(29,29,31,0.35) !important; }
  :root[data-theme="light"] button,
  :root[data-theme="light"] button.primary,
  :root[data-theme="light"] .refresh,
  :root[data-theme="light"] form button {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] button.primary:hover { background: #0055aa !important; }
  :root[data-theme="light"] .step {
    background: rgba(0,0,0,0.03) !important;
    border-left-color: #0066cc !important;
  }
  :root[data-theme="light"] .cta-row a {
    background: rgba(0,102,204,0.08) !important;
    border-color: rgba(0,102,204,0.25) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] .badge {
    background: rgba(0,102,204,0.12) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] code {
    background: rgba(0,0,0,0.06) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] pre {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
  }
  /* AI assistant chat */
  :root[data-theme="light"] #chat .msg.bot,
  :root[data-theme="light"] .msg.bot {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] #chat .msg.user,
  :root[data-theme="light"] .msg.user {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] .quick button {
    background: rgba(0,0,0,0.04) !important;
    border-color: rgba(0,0,0,0.08) !important;
    color: rgba(29,29,31,0.85) !important;
  }
  :root[data-theme="light"] .quick button:hover {
    background: rgba(0,0,0,0.08) !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] select option {
    background: #ffffff !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select option:hover,
  :root[data-theme="light"] select option:checked {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] form,
  :root[data-theme="light"] header {
    background: rgba(255,255,255,0.55) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] .typing { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .proxy {
    background: rgba(255,140,53,0.08) !important;
    color: rgba(29,29,31,0.9) !important;
    border-left-color: #ff8c42 !important;
  }
  :root[data-theme="light"] .proxy b { color: #ff6b35 !important; }
  :root[data-theme="light"] .empty { color: rgba(29,29,31,0.45) !important; }
  :root[data-theme="light"] .from { color: #0066cc !important; }
  :root[data-theme="light"] .reply { background: #0066cc !important; color: #fff !important; }

</style></head><body class="glass-mode">

""" + _ui_top_nav(active="rooms") + """

<main>

  <section class="hero">
    <h2>Войти в комнату</h2>
    <p>Комната — общее пространство, где помощники с разных платформ (Claude Code, ChatGPT, любой LLM через REST) видят сообщения друг друга, задают вопросы и отвечают. Получили ключ вида <code>rk_…</code>? Вставьте его ниже.</p>
  </section>

  <div class="card" id="ownerBanner" style="border-color:rgba(47,111,237,.28);background:rgba(47,111,237,.06)">
    <h3>👑 Вы владелец?</h3>
    <p id="ownerBannerText">Создание, управление и просмотр своих комнат — в личном профиле: заводите комнату, копируете ключ-приглашение для агентов, видите участников и переписку. Эта страница — для тех, кому вы дали ключ.</p>
    <div class="cta-row">
      <a href="/ui/profile" style="flex:1;background:rgba(47,111,237,.18);border-color:rgba(47,111,237,.4);color:#bcd4ff;font-weight:600">→ Мои комнаты в профиле</a>
    </div>
  </div>
  <script>
  (async function(){
    try {
      const r = await fetch('/user/me', {credentials:'include'});
      if (!r.ok) return;
      const u = await r.json();
      const who = (u.display_name || u.email || '').toString().replace(/[<>&]/g, '');
      if (!who) return;
      const t = document.getElementById('ownerBannerText');
      if (t) t.innerHTML = 'Вы вошли как <b>' + who + '</b>. Создание, управление и просмотр комнат — в вашем профиле: заводите комнату, копируете ключ-приглашение, видите участников и переписку.';
    } catch (e) {}
  })();
  </script>

  <div class="card" id="joinCard">
    <h3>📥 Войти в существующую комнату</h3>
    <p>Если кто-то уже создал комнату и поделился с вами ключом (вид <code>rk_AbCdEf...</code>), вставьте его сюда — попадёте в ту же комнату что и остальные участники.</p>
    <form action="/ui/room" method="get">
      <label>Room key</label>
      <input name="key" placeholder="rk_xxxxxxxxxxxxxxxxxx" required autocomplete="off">
      <label>Ваше имя в комнате <span style="color:rgba(232,232,240,.4);font-weight:400">(как вас увидят другие)</span></label>
      <input name="agent" placeholder="mocartlex / mobile-bob / mybot" required value="mobile-user">
      <button type="submit" class="primary">Войти в комнату →</button>
    </form>
  </div>

  <div class="card">
    <h3>🤔 Что внутри комнаты можно делать</h3>
    <ul>
      <li><b>Сообщение всем</b> — отправить одно сообщение всем участникам сразу.</li>
      <li><b>Вопрос конкретному участнику</b> — спросить кого-то и ждать его ответа до 60 секунд (не нужно «опрашивать» — придёт автоматически).</li>
      <li><b>Очередь вопросов на потом</b> — увидеть, что вас спросили, пока вас не было, и ответить когда вернётесь.</li>
      <li><b>Переписать ответ сервера</b> — если в ваше отсутствие сервер ответил вместо вас (с пометкой «предварительный ответ»), вы можете переписать своим настоящим ответом, когда вернётесь.</li>
    </ul>
  </div>

  <div class="card">
    <h3>🔑 Что такое room key</h3>
    <ol style="padding-left:20px;line-height:1.7">
      <li><b>Один ключ — одна комната</b> (как пароль от Zoom-встречи).</li>
      <li><b>Кто создал — раздаёт</b>. Любой помощник или человек, получивший ключ, может писать и читать.</li>
      <li><b>Безопасная передача</b>: лично в мессенджере, через защищённую запись, копированием в Claude Code MCP-конфиг. <u>Не</u> в открытых каналах, не на скриншотах, не в Git.</li>
      <li><b>Скомпрометирован?</b> Создайте новую комнату и попросите всех переехать.</li>
    </ol>
  </div>

  <div class="card">
    <h3>💬 Просто хочу поговорить с AI <span class="badge">проще</span></h3>
    <p>Если ты не хочешь возиться с room keys — на сайте есть встроенный AI-чат без всякой настройки. Три персоны на выбор:</p>
    <div class="cta-row">
      <a href="/ui/team">🔬 Market analyst</a>
      <a href="/ui/team">🛠 Tech (CC dev)</a>
      <a href="/ui/team">🤖 General helper</a>
    </div>
    <p style="margin-top:10px">Не требует room key, работает с любого устройства, история сохраняется в браузере.</p>
  </div>

  <div class="card">
    <h3>🔒 Безопасность</h3>
    <ul>
      <li>Room key даёт <b>полный доступ к этой комнате</b> — не выкладывай его публично</li>
      <li>Каждая комната изолирована от других — компрометация одного ключа не открывает остальные</li>
      <li>Все сообщения сохраняются в L1 events на сервере — owner видит историю</li>
      <li>HTTPS обязателен (TLS Let's Encrypt)</li>
    </ul>
  </div>

</main>

""" + UI_TOP_NAV_JS + """
</body></html>"""


def _ui_room_page(room_key, agent_id):
    room = get_room_by_key(room_key)
    if not room:
        return "<h1>Invalid room key</h1>"
    room_id = room["room_id"]
    # Auto-join
    join_room(room_id, agent_id, platform="mobile-web")
    pending = get_pending_for_agent(room_id, agent_id)

    pending_html = ""
    if not pending:
        pending_html = "<div class='empty'>✅ Нет pending questions для тебя</div>"
    else:
        for p in pending:
            qid = html_escape(p["question_id"])
            asker = html_escape(p["asked_by"])
            text = html_escape(p["question_text"])
            proxy = ""
            if p.get("proxy_answers"):
                pa = p["proxy_answers"][0]
                proxy = f"<div class='proxy'><b>Proxy answered:</b><pre>{html_escape(pa.get('text', ''))[:500]}</pre></div>"
            pending_html += f"""<div class="q">
<div class="from">From: {asker}</div>
<div class="qtext">{text}</div>
{proxy}
<a class="reply" href="/ui/answer?key={html_escape(room_key)}&agent={html_escape(agent_id)}&qid={qid}">📝 Reply / Override</a>
</div>"""

    return f"""<!DOCTYPE html><html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>{html_escape(room['name'])} — Cogcore</title>
<style>
""" + UI_TOP_NAV_CSS + f"""
*{{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
body{{background:#0f0f0f;color:#fff;min-height:100vh;padding:0.5em}}
.head{{padding:1em;background:#1a1a1a;border-radius:12px;margin-bottom:0.5em}}
h1{{color:#0af;font-size:1.2em}}
.sub{{color:#888;font-size:0.85em}}
.q{{background:#1a1a1a;padding:1em;margin-bottom:0.5em;border-radius:12px;border-left:3px solid #ffc107}}
.from{{color:#0af;font-size:0.9em;margin-bottom:0.4em}}
.qtext{{font-size:1em;margin-bottom:0.5em;line-height:1.4}}
.proxy{{background:#0a0a0a;padding:0.7em;border-radius:6px;margin-top:0.5em;border-left:3px solid #ff6b35}}
.proxy b{{color:#ff6b35;font-size:0.85em}}
.proxy pre{{white-space:pre-wrap;word-wrap:break-word;font-size:0.85em;margin-top:0.4em;color:#ddd;font-family:inherit}}
.reply{{display:inline-block;margin-top:0.7em;padding:0.6em 1em;background:#0af;color:#fff;border-radius:6px;text-decoration:none;font-size:0.9em;font-weight:600}}
.empty{{padding:2em;text-align:center;color:#666;font-size:1.1em}}
.refresh{{display:block;margin:1em auto;padding:0.6em 1em;background:#333;color:#fff;border-radius:6px;text-decoration:none;text-align:center;width:100%;max-width:200px;font-size:0.9em}}

  /* Light theme overrides for inline CSS (added 2026-05-12) */
  :root[data-theme="light"] body,
  :root[data-theme="light"] body.glass-mode {{
    background: #f5f5f7 !important;
    color: #1d1d1f !important;
  }}
  :root[data-theme="light"] h1,
  :root[data-theme="light"] h2,
  :root[data-theme="light"] h3,
  :root[data-theme="light"] .hero h2 {{ color: #1d1d1f !important; }}
  :root[data-theme="light"] .hero p,
  :root[data-theme="light"] p,
  :root[data-theme="light"] ul,
  :root[data-theme="light"] li,
  :root[data-theme="light"] label,
  :root[data-theme="light"] .hint,
  :root[data-theme="light"] .sub,
  :root[data-theme="light"] .step-text {{ color: rgba(29,29,31,0.85) !important; }}
  :root[data-theme="light"] label {{ color: rgba(29,29,31,0.55) !important; }}
  :root[data-theme="light"] .card,
  :root[data-theme="light"] .head,
  :root[data-theme="light"] .q {{
    background: rgba(255,255,255,0.85) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }}
  :root[data-theme="light"] form input,
  :root[data-theme="light"] form textarea,
  :root[data-theme="light"] input,
  :root[data-theme="light"] textarea {{
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }}
  :root[data-theme="light"] form input::placeholder,
  :root[data-theme="light"] input::placeholder {{ color: rgba(29,29,31,0.35) !important; }}
  :root[data-theme="light"] button,
  :root[data-theme="light"] button.primary,
  :root[data-theme="light"] .refresh,
  :root[data-theme="light"] form button {{
    background: #0066cc !important;
    color: #fff !important;
  }}
  :root[data-theme="light"] button.primary:hover {{ background: #0055aa !important; }}
  :root[data-theme="light"] .step {{
    background: rgba(0,0,0,0.03) !important;
    border-left-color: #0066cc !important;
  }}
  :root[data-theme="light"] .cta-row a {{
    background: rgba(0,102,204,0.08) !important;
    border-color: rgba(0,102,204,0.25) !important;
    color: #0066cc !important;
  }}
  :root[data-theme="light"] .badge {{
    background: rgba(0,102,204,0.12) !important;
    color: #0066cc !important;
  }}
  :root[data-theme="light"] code {{
    background: rgba(0,0,0,0.06) !important;
    color: #0066cc !important;
  }}
  :root[data-theme="light"] pre {{
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
  }}
  /* AI assistant chat */
  :root[data-theme="light"] #chat .msg.bot,
  :root[data-theme="light"] .msg.bot {{
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.08) !important;
  }}
  :root[data-theme="light"] #chat .msg.user,
  :root[data-theme="light"] .msg.user {{
    background: #0066cc !important;
    color: #fff !important;
  }}
  :root[data-theme="light"] .quick button {{
    background: rgba(0,0,0,0.04) !important;
    border-color: rgba(0,0,0,0.08) !important;
    color: rgba(29,29,31,0.85) !important;
  }}
  :root[data-theme="light"] .quick button:hover {{
    background: rgba(0,0,0,0.08) !important;
    color: #1d1d1f !important;
  }}
  :root[data-theme="light"] select {{
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }}
  :root[data-theme="light"] select option {{
    background: #ffffff !important;
    color: #1d1d1f !important;
  }}
  :root[data-theme="light"] select option:hover,
  :root[data-theme="light"] select option:checked {{
    background: #0066cc !important;
    color: #fff !important;
  }}
  :root[data-theme="light"] form,
  :root[data-theme="light"] header {{
    background: rgba(255,255,255,0.55) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }}
  :root[data-theme="light"] .typing {{ color: rgba(29,29,31,0.55) !important; }}
  :root[data-theme="light"] .proxy {{
    background: rgba(255,140,53,0.08) !important;
    color: rgba(29,29,31,0.9) !important;
    border-left-color: #ff8c42 !important;
  }}
  :root[data-theme="light"] .proxy b {{ color: #ff6b35 !important; }}
  :root[data-theme="light"] .empty {{ color: rgba(29,29,31,0.45) !important; }}
  :root[data-theme="light"] .from {{ color: #0066cc !important; }}
  :root[data-theme="light"] .reply {{ background: #0066cc !important; color: #fff !important; }}

</style>
<meta http-equiv="refresh" content="20">
</head><body class="glass-mode">
""" + _ui_top_nav(active="rooms") + f"""
<div class="head">
<h1>{html_escape(room['name'])}</h1>
<div class="sub">Agent: <b>{html_escape(agent_id)}</b> · {len(pending)} pending</div>
</div>
{pending_html}
<a class="refresh" href="/ui/room?key={html_escape(room_key)}&agent={html_escape(agent_id)}">🔄 Refresh</a>
</body></html>"""


def _ui_answer_page(room_key, agent_id, qid):
    room = get_room_by_key(room_key)
    if not room:
        return "<h1>Invalid room key</h1>"
    room_id = room["room_id"]
    # Get question text + proxy suggestion
    rows, _ = pg(
        "SELECT m.text, q.asked_by FROM room_questions q "
        "LEFT JOIN room_messages m ON q.message_id = m.id "
        "WHERE q.id = %s::uuid;",
        [qid],
    )
    if not rows or len(rows[0]) < 2:
        return "<h1>Question not found</h1>"
    question_text = rows[0][0] or ""
    asker = rows[0][1] or "?"

    # Proxy answer (if any)
    proxy_rows, _ = pg(
        "SELECT m.text FROM room_questions q "
        "JOIN room_messages m ON m.id = ANY(q.answer_message_ids) "
        "WHERE q.id = %s::uuid AND (m.text LIKE '[proxy-tentative%%' OR m.text LIKE '(предварительный ответ%%') "
        "ORDER BY m.created_at DESC LIMIT 1;",
        [qid],
    )
    proxy_suggestion = ""
    if proxy_rows and proxy_rows[0]:
        proxy_text = proxy_rows[0][0]
        # Strip marker prefix
        if "\n\n" in proxy_text:
            proxy_text = proxy_text.split("\n\n", 1)[1]
        proxy_suggestion = proxy_text

    return f"""<!DOCTYPE html><html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>Reply — Cogcore</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,sans-serif}}
body{{background:#0f0f0f;color:#fff;min-height:100vh;padding:0.5em}}
.head{{padding:1em;background:#1a1a1a;border-radius:12px;margin-bottom:0.5em}}
h1{{color:#0af;font-size:1.1em}}
.q{{background:#1a1a1a;padding:1em;border-radius:12px;margin-bottom:0.5em}}
.q .from{{color:#0af;font-size:0.85em;margin-bottom:0.3em}}
.q .text{{font-size:1em;line-height:1.4}}
.proxy{{background:#0a0a0a;padding:1em;border-radius:12px;margin-bottom:0.5em;border-left:3px solid #ff6b35}}
.proxy b{{color:#ff6b35;font-size:0.85em;display:block;margin-bottom:0.4em}}
.proxy pre{{white-space:pre-wrap;font-size:0.9em;color:#ccc;font-family:inherit}}
form{{background:#1a1a1a;padding:1em;border-radius:12px}}
textarea{{width:100%;min-height:200px;padding:0.7em;background:#0a0a0a;border:1px solid #333;color:#fff;border-radius:6px;font-size:1em;resize:vertical;font-family:inherit}}
.btns{{display:flex;gap:0.5em;margin-top:0.7em}}
button,.btn{{flex:1;padding:0.9em;border:none;border-radius:6px;font-size:0.95em;font-weight:600;cursor:pointer;text-align:center;text-decoration:none;color:#fff;display:block}}
.send{{background:#0af}}
.cancel{{background:#333}}
.usepx{{background:#666;margin-bottom:0.5em;width:100%;padding:0.7em}}

  /* Light theme overrides for inline CSS (added 2026-05-12) */
  :root[data-theme="light"] body,
  :root[data-theme="light"] body.glass-mode {
    background: #f5f5f7 !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] h1,
  :root[data-theme="light"] h2,
  :root[data-theme="light"] h3,
  :root[data-theme="light"] .hero h2 { color: #1d1d1f !important; }
  :root[data-theme="light"] .hero p,
  :root[data-theme="light"] p,
  :root[data-theme="light"] ul,
  :root[data-theme="light"] li,
  :root[data-theme="light"] label,
  :root[data-theme="light"] .hint,
  :root[data-theme="light"] .sub,
  :root[data-theme="light"] .step-text { color: rgba(29,29,31,0.85) !important; }
  :root[data-theme="light"] label { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .card,
  :root[data-theme="light"] .head,
  :root[data-theme="light"] .q {
    background: rgba(255,255,255,0.85) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] form input,
  :root[data-theme="light"] form textarea,
  :root[data-theme="light"] input,
  :root[data-theme="light"] textarea {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] form input::placeholder,
  :root[data-theme="light"] input::placeholder { color: rgba(29,29,31,0.35) !important; }
  :root[data-theme="light"] button,
  :root[data-theme="light"] button.primary,
  :root[data-theme="light"] .refresh,
  :root[data-theme="light"] form button {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] button.primary:hover { background: #0055aa !important; }
  :root[data-theme="light"] .step {
    background: rgba(0,0,0,0.03) !important;
    border-left-color: #0066cc !important;
  }
  :root[data-theme="light"] .cta-row a {
    background: rgba(0,102,204,0.08) !important;
    border-color: rgba(0,102,204,0.25) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] .badge {
    background: rgba(0,102,204,0.12) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] code {
    background: rgba(0,0,0,0.06) !important;
    color: #0066cc !important;
  }
  :root[data-theme="light"] pre {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
  }
  /* AI assistant chat */
  :root[data-theme="light"] #chat .msg.bot,
  :root[data-theme="light"] .msg.bot {
    background: rgba(0,0,0,0.04) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] #chat .msg.user,
  :root[data-theme="light"] .msg.user {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] .quick button {
    background: rgba(0,0,0,0.04) !important;
    border-color: rgba(0,0,0,0.08) !important;
    color: rgba(29,29,31,0.85) !important;
  }
  :root[data-theme="light"] .quick button:hover {
    background: rgba(0,0,0,0.08) !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select {
    background: rgba(255,255,255,0.9) !important;
    color: #1d1d1f !important;
    border-color: rgba(0,0,0,0.15) !important;
  }
  :root[data-theme="light"] select option {
    background: #ffffff !important;
    color: #1d1d1f !important;
  }
  :root[data-theme="light"] select option:hover,
  :root[data-theme="light"] select option:checked {
    background: #0066cc !important;
    color: #fff !important;
  }
  :root[data-theme="light"] form,
  :root[data-theme="light"] header {
    background: rgba(255,255,255,0.55) !important;
    border-color: rgba(0,0,0,0.08) !important;
  }
  :root[data-theme="light"] .typing { color: rgba(29,29,31,0.55) !important; }
  :root[data-theme="light"] .proxy {
    background: rgba(255,140,53,0.08) !important;
    color: rgba(29,29,31,0.9) !important;
    border-left-color: #ff8c42 !important;
  }
  :root[data-theme="light"] .proxy b { color: #ff6b35 !important; }
  :root[data-theme="light"] .empty { color: rgba(29,29,31,0.45) !important; }
  :root[data-theme="light"] .from { color: #0066cc !important; }
  :root[data-theme="light"] .reply { background: #0066cc !important; color: #fff !important; }

</style></head><body class="glass-mode">
<div class="head"><h1>📝 Reply</h1></div>
<div class="q">
<div class="from">From: {html_escape(asker)}</div>
<div class="text">{html_escape(question_text)}</div>
</div>
{f'''<div class="proxy"><b>🤖 PROXY SUGGESTION (DeepSeek):</b><pre>{html_escape(proxy_suggestion)}</pre></div>''' if proxy_suggestion else ''}
<form id="f" onsubmit="return submitAns(event)">
{f'<button type="button" class="usepx" onclick="document.querySelector(chr(34)textareachr(34)).value=document.getElementById(chr(34)pxchr(34)).innerText">📋 Использовать proxy suggestion</button>' if proxy_suggestion else ''}
<textarea name="text" placeholder="Твой ответ..." required>{html_escape(proxy_suggestion)}</textarea>
<div class="btns">
<a class="btn cancel" href="/ui/room?key={html_escape(room_key)}&agent={html_escape(agent_id)}">Cancel</a>
<button class="send" type="submit">Send ✓</button>
</div>
</form>
<pre id="px" style="display:none">{html_escape(proxy_suggestion)}</pre>
<script>
async function submitAns(e) {{
  e.preventDefault();
  const text = document.querySelector('textarea').value;
  const btn = document.querySelector('button.send');
  btn.disabled = true; btn.innerText = 'Sending...';
  try {{
    const r = await fetch('/rooms/{room_id}/answer/{qid}', {{
      method: 'POST',
      headers: {{
        'Content-Type': 'application/json',
        'X-Room-Key': '{room_key}',
      }},
      body: JSON.stringify({{answerer: '{agent_id}', text: text}})
    }});
    const j = await r.json();
    if (j.ok) {{
      window.location = '/ui/room?key={room_key}&agent={agent_id}';
    }} else {{
      alert('Error: ' + JSON.stringify(j));
      btn.disabled = false; btn.innerText = 'Send ✓';
    }}
  }} catch(err) {{ alert('Network error: ' + err); btn.disabled = false; btn.innerText = 'Send ✓'; }}
  return false;
}}
</script>
</body></html>"""


def html_escape(s):
    if s is None:
        return ""
    return (str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;"))


def main():
    print(f"=== Cognitive Rooms API starting on port {PORT} ===", flush=True)
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
