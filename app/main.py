"""Cognitive Core FastAPI bootstrap.

Изменения 2026-05-17:
  • Подключены auth_router + user_router (магик-ссылка вход + профиль)
  • /ui/login → sandbox/login.html
  • /ui/profile → sandbox/profile.html
  • CORS allow_credentials=True для /auth/* и /user/* (нужно для cookies),
    остальные endpoints — без credentials (агенты ходят через X-API-Key)
  • Secret-redaction middleware в логах (Phase 3 task 3.2)
"""
import asyncio
import os
import re
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app.api.weekly_report import can_open_weekly
from app.api.weekly_report import router as weekly_router
from app.config import settings
from app.db.postgres import close_db, init_db
from app.db.redis import close_redis, init_redis
from app.db.s3 import init_s3
from app.services.metrics import log_event, track_http

__version__ = "0.6.0"  # bumped 2026-05-17 (accounts + email)

_start_time: datetime | None = None
_scheduler_task: asyncio.Task | None = None
_outbox_publisher = None  # OutboxPublisher instance


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Инициализация всех подключений при старте."""
    global _scheduler_task, _start_time, _outbox_publisher
    _start_time = datetime.now(timezone.utc)
    log_event("info", "Starting Cognitive Core", version=__version__)
    await init_db()
    await init_redis()
    # S3/MinIO init is best-effort: a missing/unreachable object store must NOT
    # abort API startup (media endpoints will surface the error lazily). Without
    # this guard the app crashes at boot if MinIO is down — and the CI db-tests
    # env has no MinIO service, so eager bucket-ensure raised ConnectionRefused.
    try:
        init_s3()
    except Exception as e:
        log_event("warn", "S3/MinIO init skipped (object store unreachable)", error=str(e)[:200])

    from app.worker import scheduler_loop
    _scheduler_task = asyncio.create_task(scheduler_loop())

    # Outbox Publisher для NATS-replication. Если nats-py не установлен или
    # NATS недоступен — publisher тихо retry'ит, основная система не страдает.
    try:
        from app.db.postgres import get_pool
        from app.replication import OutboxPublisher
        pool = await get_pool()
        if pool is not None:
            _outbox_publisher = OutboxPublisher(pool)
            await _outbox_publisher.start()
            log_event("info", "OutboxPublisher started")
    except Exception as e:
        log_event("warn", "OutboxPublisher disabled", error=str(e))

    # Pre-cache Whisper модели в фоне. Если её ещё нет в volume — закачается
    # с HuggingFace при старте api, а не при первом upload'е. Загружаем не-
    # блокирующе через task: 30-60с на cold-cache, но api уже принимает запросы.
    async def _prefetch_whisper():
        try:
            from app.services.media_analyzer import _get_whisper_model
            await asyncio.to_thread(_get_whisper_model)
            log_event("info", "Whisper model pre-cached")
        except Exception as e:
            log_event("warn", "Whisper pre-cache failed", error=str(e)[:200])
    asyncio.create_task(_prefetch_whisper())

    # Eager warm-up of the embedding model so the FIRST cognitive_recall after a
    # (re)start doesn't time out on a cold model load (~20-40s). Non-blocking; runs
    # per uvicorn worker. Also flips /health embedding provider off 'not-initialized'.
    async def _warm_embedder():
        try:
            from app.services.embedder import warm_up
            prov = await asyncio.to_thread(warm_up)
            log_event("info", "Embedder warmed up", provider=prov)
        except Exception as e:
            log_event("warn", "Embedder warm-up failed", error=str(e)[:200])
    asyncio.create_task(_warm_embedder())

    # Media cleanup loop — TTL 15 мин, scan каждые 5 мин (owner-decision).
    # Удаляет MinIO files старше TTL, L1 metadata остаётся вечно.
    try:
        from app.services.media_cleanup import cleanup_loop as _media_cleanup_loop
        _media_cleanup_task = asyncio.create_task(_media_cleanup_loop())
        app.state.media_cleanup_task = _media_cleanup_task
        log_event("info", "media_cleanup loop started (TTL=15min)")
    except Exception as e:
        log_event("warn", "media_cleanup loop failed to start", error=str(e))

    # Слушатель room_event для уведомлений. Событие шлёт триггер
    # room_msg_notify, который стоит с апреля; сервис комнат не трогаем.
    # Выключен целиком, если ключи VAPID не заданы.
    try:
        from app.api.push import start_room_listener
        await start_room_listener()
    except Exception as e:
        log_event("warn", "push listener failed to start", error=str(e)[:200])

    log_event("info", "Cognitive Core ready")
    yield

    try:
        from app.api.push import stop_room_listener
        await stop_room_listener()
    except Exception:
        pass
    if _outbox_publisher:
        await _outbox_publisher.stop()
    if _scheduler_task:
        _scheduler_task.cancel()
    if hasattr(app.state, "media_cleanup_task"):
        app.state.media_cleanup_task.cancel()
    await close_db()
    await close_redis()
    log_event("info", "Cognitive Core shutdown")


app = FastAPI(
    title="Cognitive Core",
    description="5-слойная система памяти с AI-куратором + аккаунты",
    version=__version__,
    lifespan=lifespan,
)

# CORS: разрешены креды для cookie-flow. Origins по умолчанию — все.
# Для production'а ставим в .env CORS_ORIGINS_CSV="https://aimail.art,https://mcp.me-ai.ru,https://mcp.ии-память.рф"
_origins_env = os.getenv("CORS_ORIGINS_CSV", "").strip()
if _origins_env:
    _origins = [o.strip() for o in _origins_env.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    # Без явных origins нельзя совмещать "*" + credentials=True (браузер откажет).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )


# ─────────────────────────────────────────────────────────────────────────
# Secret-redaction для логов (Phase 3 task 3.2)
# ─────────────────────────────────────────────────────────────────────────
_REDACT_HEADERS = {
    "authorization", "x-api-key", "x-room-key", "x-session-id",
    "cookie", "set-cookie",
}
_REDACT_QUERY_RE = re.compile(
    r"\b(token|api_key|apikey|key|password|secret)=([^&\s]+)",
    re.IGNORECASE,
)


def _redact_path(path: str, query: str) -> str:
    """Маскирует sensitive query-параметры в пути для логирования."""
    if not query:
        return path
    masked = _REDACT_QUERY_RE.sub(r"\1=***", query)
    return f"{path}?{masked}"


# HTTP метрики + логирование middleware
class BearerApiKeyShim:
    """`Authorization: Bearer <ключ агента>` → `X-API-Key`.

    Codex CLI умеет подключать Streamable-HTTP MCP только с bearer-токеном
    (`codex mcp add --url … --bearer-token-env-var …`), заголовок X-API-Key ему
    не задать. Без этого GPT-агенты владельца (codex-cli, codex-app) жили без
    общей памяти («MCP никогда», 06.09). Шим подставляет ключ ТОЛЬКО когда
    X-API-Key отсутствует, дальше работает обычная проверка verify_api_key —
    те же ключи, тот же гейт владельца.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = scope.get("headers") or []
            names = {k for k, _ in headers}
            if b"x-api-key" not in names:
                for k, v in headers:
                    if k == b"authorization" and v[:7].lower() == b"bearer ":
                        token = v[7:].strip()
                        if token:
                            scope["headers"] = list(headers) + [(b"x-api-key", token)]
                        break
        await self.app(scope, receive, send)


app.add_middleware(BearerApiKeyShim)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    # Для лога — маскируем токены в URL
    safe_path = request.url.path
    if settings.log_redact_secrets and request.url.query:
        safe_path = _redact_path(request.url.path, request.url.query)

    # Сквозной request_id: берём клиентский X-Request-Id (если он короткий и
    # безопасный), иначе генерируем. Виден в логах, в ответе и в тексте ошибок
    # MCP-инструментов — чтобы «ответ ушёл в никуда» можно было найти.
    incoming = (request.headers.get("x-request-id") or "").strip()
    request_id = incoming if 0 < len(incoming) <= 64 and incoming.isprintable() else uuid.uuid4().hex[:16]
    request.state.request_id = request_id

    trace_id = log_event("info", "request", method=request.method, path=safe_path,
                         request_id=request_id)
    start = time.monotonic()
    response = await call_next(request)
    duration = time.monotonic() - start
    track_http(request.method, request.url.path, response.status_code, duration)
    log_event("info", "response", trace_id=trace_id, method=request.method,
              path=safe_path, status=response.status_code, duration_ms=round(duration * 1000, 2),
              request_id=request_id)
    response.headers["X-Request-Id"] = request_id
    return response


SANDBOX_DIR = os.path.join(os.path.dirname(__file__), "..", "sandbox")
app.mount("/static", StaticFiles(directory=SANDBOX_DIR), name="static")


# UI HTML-страницы — НЕ кешируем (часто меняем дизайн + auth-зависимый контент).
# Static (CSS/JS/SVG) кешируется через query-string version, а HTML всегда свежий.
_NO_CACHE_HTML = {"Cache-Control": "no-store, no-cache, must-revalidate"}


# Единый источник верхнего навбара для sandbox-страниц (E, 2026-05-29).
# Раньше <nav class="top-nav"> копировался в каждый HTML → «прыжки» при рассинхроне
# (#143). Теперь страница содержит плейсхолдер <!-- TOPNAV -->, а _html() подставляет
# render_top_nav(). Rooms-сервис рендерит навбар сам (_ui_top_nav в cognitive-rooms.py).
_TOPNAV_ITEMS = (
    ("/", "Главная", "home"),
    ("/ui/pricing", "Тарифы", "pricing"),
    # «AI-чат» (/ui/team) убран из меню 2026-05-30: личный ассистент теперь —
    # плавающее окно (на всех страницах), а командные чаты — «Комнаты».
    # Страница /ui/team остаётся доступной по прямой ссылке.
    ("/ui", "Комнаты", "rooms"),
    ("/ui/memory", "Память", "memory"),
    ("/ui/shared-tools", "Инструменты", "tools"),
    ("/ui/profile", "Профиль", "profile"),
    ("/sandbox", "API", "api"),
)
_PAGE_ACTIVE = {
    "home.html": "home",
    "pricing.html": "pricing",
    "index.html": "api",
    "dashboard.html": "rooms",
    "webchat.html": "chat",
    "profile.html": "profile",
    "memory.html": "memory",
    "shared-tools.html": "tools",
}


_WORKSPACE_HEADER = """
<header class="top-bar">
  <a class="brand" href="/"><span class="brand-icon"><span class="brand-dot"></span></span><span class="brand-name">Cognitive Core</span></a>
  <!-- TOPNAV -->
  <div class="top-status"><button class="theme-toggle" onclick="toggleTheme()" aria-label="Сменить тему" title="Сменить тему">
    <svg class="icon icon-sun" aria-hidden="true"><use href="/static/icons.svg#sun"/></svg>
    <svg class="icon icon-moon" aria-hidden="true"><use href="/static/icons.svg#moon"/></svg></button></div>
</header>"""


def render_top_nav(active: str = "", *, show_weekly: bool = False) -> str:
    parts = ['<nav class="top-nav">']
    for href, label, key in _TOPNAV_ITEMS:
        if key == "pricing" and private_access.enabled():
            label = "Доступ"
        cls = ' class="active" aria-current="page"' if key == active else ""
        parts.append(f'<a href="{href}"{cls}>{label}</a>')
        if key == "home" and show_weekly:
            parts.append('<a href="/weekly">Недельный обзор</a>')
    parts.append("</nav>")
    return "".join(parts)


def _html(path: str, *, show_weekly: bool = False):
    full = os.path.join(SANDBOX_DIR, path)
    try:
        with open(full, encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return FileResponse(full, headers=_NO_CACHE_HTML)
    if "<!-- WORKSPACE_HEADER -->" in content:
        content = content.replace("<!-- WORKSPACE_HEADER -->", _WORKSPACE_HEADER)
    if "<!-- TOPNAV -->" in content:
        nav = render_top_nav(_PAGE_ACTIVE.get(path, ""), show_weekly=show_weekly)
        content = content.replace("<!-- TOPNAV -->", nav)
    if path == "home.html" and show_weekly:
        content = content.replace(
            "<!-- OWNER_WEEKLY -->",
            '<a href="/weekly"><svg class="icon" aria-hidden="true">'
            '<use href="/static/icons.svg#layers"/></svg>Недельный обзор</a>',
        )
    if path == "profile.html" and show_weekly:
        content = content.replace("<!-- OWNER_WEEKLY_RAIL -->", '<a href="/weekly">Недельный обзор</a>')
        content = content.replace(
            "<!-- OWNER_WEEKLY_CARD -->",
            '<a href="/weekly"><svg class="icon" aria-hidden="true"><use href="/static/icons.svg#layers"/></svg>'
            '<strong>Недельный обзор</strong><span>Открыть последний выпуск</span></a>',
        )
    if path == "login.html" and private_access.enabled():
        content = content.replace("Письмо отправлено на ваш адрес. Введите 6 цифр из него.",
                                  "Если владелец добавил ваш адрес, введите 6 цифр из письма.")
        content = content.replace('<div class="login-card">',
                                  '<div class="login-card"><p>Вход по приглашению владельца.</p>')
    content = _inject_assistant_widget(content)
    return HTMLResponse(content, headers=_NO_CACHE_HTML)


async def _owner_landing(path: str, request: Request):
    response = _html(path, show_weekly=await can_open_weekly(request))
    response.headers["Vary"] = "Cookie"
    return response


# Плавающий ассистент — компактное окно поверх любой страницы (как у Claude),
# расширяемое под будущие инструменты. Инжектится скриптом перед </body> на
# каждой выдаваемой странице. Сам виджет (sandbox/assistant-widget.js) скрывается
# на /ui/ask и /ui/login, общается с оркестратором по SSO-cookie сайта.
_ASSISTANT_WIDGET_TAG = '<script src="/static/assistant-widget.js?v=20260530e" defer></script>'

# Кнопка «Чат» в правой части top-bar (перед переключателем темы) — единый вход
# в веб-чат /chat со ВСЕХ страниц. Инжектится JS'ом, чтобы не править header
# каждой страницы отдельно (2026-07-06). No-op, если .top-bar нет.
_CHAT_BUTTON_TAG = (
    "<script>(function(){"
    "var tb=document.querySelector('.top-bar');if(!tb)return;"
    "if(tb.querySelector('.topbar-chat'))return;"
    "var a=document.createElement('a');a.href='/static/chat-prototype.html?v='+encodeURIComponent('" + str(int(time.time())) + "');a.className='topbar-chat';"
    "a.title='Веб-приложение';a.innerHTML='\\uD83D\\uDCF1 \\u041F\\u0440\\u0438\\u043B\\u043E\\u0436\\u0435\\u043D\\u0438\\u0435';"
    "a.style.cssText='display:inline-flex;align-items:center;gap:6px;padding:7px 15px;"
    "margin:0 8px;border-radius:999px;background:#0a84ff;color:#fff;font-weight:600;"
    "font-size:14px;text-decoration:none;white-space:nowrap';"
    "var tt=tb.querySelector('.theme-toggle');"
    "if(tt&&tt.parentNode){tt.parentNode.insertBefore(a,tt);}else{tb.appendChild(a);}"
    "})();</script>"
)


def _inject_assistant_widget(content: str) -> str:
    if "</body>" not in content:
        return content
    tags = ""
    if "assistant-widget.js" not in content:
        tags += _ASSISTANT_WIDGET_TAG
    if "topbar-chat" not in content:
        tags += _CHAT_BUTTON_TAG
    return content.replace("</body>", tags + "</body>", 1) if tags else content


# Favicon — браузеры автоматически запрашивают /favicon.ico на каждой странице.
# Без этого route на каждой странице будет 404 в консоли. SVG-иконка inline,
# без отдельного файла. Кешируется на сутки.
_FAVICON_SVG = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    b'<rect width="64" height="64" rx="14" fill="#58a6ff"/>'
    b'<text x="50%" y="58%" font-size="34" font-weight="700" fill="white" '
    b'text-anchor="middle" font-family="system-ui">C</text>'
    b'</svg>'
)


@app.get("/favicon.ico")
async def favicon():
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/")
async def home_page(request: Request):
    """Главная: объяснение идеи проекта + быстрый старт."""
    return await _owner_landing("home.html", request)


app.include_router(weekly_router)


@app.get("/sandbox")
async def sandbox_page():
    """API-песочница: формы для всех эндпоинтов."""
    return _html("index.html")


@app.get("/metrics")
async def metrics():
    """Prometheus-метрики."""
    from app.services.metrics import get_metrics
    return Response(content=get_metrics(), media_type="text/plain; charset=utf-8")


@app.get("/ab-stats")
async def ab_stats():
    """A/B статистика по моделям (durable: Redis, переживает рестарт)."""
    from app.services.llm_client import get_ab_stats
    return await get_ab_stats()


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    """Санитайзер и другие валидаторы выбрасывают ValueError → 422."""
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc)},
    )


# ─────────────────────────────────────────────────────────────────────────
# Регистрация роутеров
# ─────────────────────────────────────────────────────────────────────────
from app.api.agents import router as agents_router
from app.api.agents_collab import router as agents_collab_router
from app.api.coord import router as coord_router
from app.api.dashboard import router as dashboard_router
from app.api.demo import router as demo_router
from app.api.events import router as events_router
from app.api.memory import router as memory_router
from app.api.onboard import router as onboard_router
from app.api.operative import router as operative_router
from app.api.rules import router as rules_router
from app.api.tools import router as tools_router
from app.api.trading import router as trading_router

app.include_router(events_router)
app.include_router(operative_router)
app.include_router(memory_router)
app.include_router(tools_router)
app.include_router(trading_router)
app.include_router(dashboard_router)
app.include_router(demo_router)
app.include_router(agents_router)
app.include_router(agents_collab_router)
app.include_router(coord_router)
from app.api.coord_tasks import router as coord_tasks_router

app.include_router(coord_tasks_router)
app.include_router(onboard_router)
app.include_router(rules_router)
from app.api.replication import router as replication_router

app.include_router(replication_router)
from app.api.mcp_protocol import router as mcp_router

app.include_router(mcp_router)

# Новые роутеры (2026-05-17): аккаунты + magic-link авторизация
from app.api import private_access
from app.api.auth import router as auth_router
from app.api.owner_tools import router as owner_tools_router
from app.api.push import router as push_router
from app.api.room_delivery import router as room_delivery_router
from app.api.room_tool_reports import router as room_tool_reports_router
from app.api.user import router as user_router
from app.api.user_memory import router as user_memory_router

app.include_router(auth_router)
app.include_router(private_access.router)
if private_access.enabled():
    app.middleware("http")(private_access.page_filter)
app.include_router(user_router)
app.include_router(room_tool_reports_router)
app.include_router(room_delivery_router)
app.include_router(user_memory_router)
app.include_router(owner_tools_router)
from app.api.team_rules import router as team_rule_router

app.include_router(team_rule_router)
app.include_router(push_router)

# Frontend error reporter (2026-05-20): /api/errors POST/GET
from app.api.docs_serve import router as docs_serve_router
from app.api.errors import router as errors_router

app.include_router(errors_router)
app.include_router(docs_serve_router)

# Media upload + analyze (2026-05-20): /api/media/{video,image,list,frame/...}
from app.api.media import router as media_router

app.include_router(media_router)

# Video generation (Phase post-launch 2026-05-26): /api/video/{generate,status/{id}}
# Per-tenant Kling/Sora API key через user_external_keys table
from app.api.video import router as video_router  # noqa: E402

app.include_router(video_router)

# Billing (Phase post-launch 2026-05-26): Stripe + ЮKassa subscriptions
# /api/billing/checkout/{tier}, /webhook/{provider}, /subscriptions/me
from app.api.admin_audit import router as admin_audit_router
from app.api.admin_slo import router as admin_slo_router
from app.api.billing import router as billing_router  # noqa: E402
from app.api.webhooks import router as webhooks_router

app.include_router(billing_router)
app.include_router(admin_slo_router)
app.include_router(admin_audit_router)
app.include_router(webhooks_router)

# Unified Agent Onboarding wizard (2026-05-21): /user/connect/* + /user/agents/{id}/verify
from app.api.connect import router as connect_router
from app.api.connect import verify_router as agents_verify_router

app.include_router(connect_router)
app.include_router(agents_verify_router)

# OpenAPI generator для ChatGPT Custom GPT (2026-05-21): /api/openapi/cognitive.{json,yaml}
from app.api.openapi_gen import router as openapi_router

app.include_router(openapi_router)

# Admin tenants management (Phase 5B 2026-05-22): /admin/tenants + tier change/suspend
from app.api.admin import router as admin_router

app.include_router(admin_router)

# Per-tenant external AI provider keys (2026-05-24): /user/settings/external-key*
# Owner-mandate: opt-in tenant keys для Qwen / MiniMax / GigaChat / Claude / OpenAI / Gemini,
# чтобы каждый платил со своего api_key, а не со shared платформенного.
from app.api.user_settings import router as user_settings_router

app.include_router(user_settings_router)


# ─────────────────────────────────────────────────────────────────────────
# UI страницы
# ─────────────────────────────────────────────────────────────────────────
@app.get("/ui")
async def dashboard_page():
    """Web-дашборд: live-метрики, обозреватель слоёв, графики."""
    return _html("dashboard.html")


@app.get("/coordination")
async def coordination_page():
    """The shared task ledger; default nginx route, outside the rooms /ui proxy."""
    return _html("coordination.html")


@app.get("/ui/login")
async def login_page():
    """Страница входа — magic-link."""
    return _html("login.html")


@app.get("/ui/room")
async def room_page():
    """Один UI на комнаты (2026-09-05, Фаза 1 плана «связь owner↔флот»).

    Раньше здесь жил room.html: опрос setInterval 5с, без service worker и
    push, свои прикрепления и typing-бар — второй интерфейс, разошедшийся с
    /chat (long-poll /wait, PWA, push). Теперь /ui/room и /chat — одна
    страница; старые ссылки /ui/room?id=<room> открывают ту же комнату.
    room.html оставлен на /ui/room-legacy как аварийный запасной выход.
    """
    return _html("webchat.html")


@app.get("/ui/room-legacy")
async def room_page_legacy():
    return _html("room.html")


@app.get("/ui/profile")
async def profile_page(request: Request):
    """Профиль — мои комнаты, помощники, устройства."""
    return await _owner_landing("profile.html", request)


@app.get("/ui/memory")
async def owner_memory_page():
    return _html("memory.html")


@app.get("/ui/team-decisions")
async def team_decisions_page():
    return _html("team-decisions.html")


@app.get("/ui/shared-tools")
async def owner_tools_page():
    return _html("shared-tools.html")


@app.get("/sw.js")
async def service_worker():
    """Service worker с корня, а не из /static/.

    Область действия воркера не может быть шире каталога, из которого он
    отдан: с /static/sw.js он не покрыл бы ни /chat, ни уведомления. Поэтому
    отдельный маршрут в корне плюс заголовок Service-Worker-Allowed.

    no-store обязателен: браузер кэширует сам файл воркера, и без запрета
    обновление приложения не доезжает до тех, у кого он уже установлен.
    """
    return FileResponse(
        os.path.join(SANDBOX_DIR, "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-store", "Service-Worker-Allowed": "/"},
    )


@app.get("/chat")
async def webchat_page():
    """Веб-чат: единая страница-обёртка над комнатами владельца (session-auth,
    room-picker). На /chat (а не /ui/chat), чтобы nginx рутил в cognitive_api
    по дефолтному `location /`, минуя rooms-сервис (:9098), который забирает /ui/*."""
    return _html("webchat.html")


@app.get("/ui/admin/errors")
async def admin_errors_page():
    """Админ-панель: лог фронтенд-ошибок. Доступ проверяется в API
    (/api/errors требует is_admin). HTML отдаётся всем, но если нет
    прав — страница покажет 'Нужны права администратора'."""
    return _html("admin-errors.html")


@app.get("/ui/admin/media")
async def admin_media_page():
    """Админ-панель: загрузка видео/картинок с авто-анализом."""
    return _html("admin-media.html")


@app.get("/ui/admin/rule-proposals")
async def admin_rule_proposals_page():
    """Admin: review pending rule proposals from tenants."""
    return _html("admin-rule-proposals.html")


@app.get("/ui/connect")
async def connect_page():
    """Wizard «Подключить помощника» — 5-step flow для любой платформы."""
    return _html("connect.html")


@app.get("/ui/connect/mobile")
async def connect_mobile_page():
    """Mobile QR landing — single-screen с api_key + iOS Shortcut/Tasker hint."""
    return _html("connect-mobile.html")


@app.get("/ui/pricing")
async def pricing_page(request: Request):
    """Phase 5B — публичная landing с тарифами (Free / Pro / Enterprise)."""
    if private_access.enabled():
        await private_access.owner_only(request)
        return _html("private-access.html")
    return _html("pricing.html")


@app.get("/ui/trading")
async def trading_page():
    """Trading dashboard: портфель, котировки+сентимент, ордера, история."""
    return _html("trading.html")


@app.get("/ui/welcome")
async def welcome_page():
    """Phase 5C — onboarding flow после OTP signup. 3 шага до first remember."""
    return _html("welcome.html")


@app.get("/ui/admin/tenants")
async def admin_tenants_page():
    """Phase 5B — admin-only список tenant'ов с usage + actions. Auth-gate в JS."""
    return _html("admin-tenants.html")


# ─────────────────────────────────────────────────────────────────────────
# Static installers: cogmedia + install-cogcore.{sh,ps1} раздаются как
# обычные файлы из sandbox/ (через StaticFiles mount выше). Source-of-truth
# живёт в scripts/, копии в sandbox/ обновляются при коммите. Это потому
# что StaticFiles mount перехватывает /static/* раньше route handlers,
# и явные @app.get('/static/...') routes были бы недостижимы.
# ─────────────────────────────────────────────────────────────────────────


# Алиасы для login (на случай закладок с trailing slash, короткого пути и т.п.)
@app.get("/login")
@app.get("/signin")
@app.get("/войти")
@app.get("/ui/login/")
@app.get("/auth/login")
async def login_aliases():
    """Все распространённые варианты URL для входа → редирект на /ui/login."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/ui/login", status_code=301)


@app.get("/profile")
@app.get("/ui/profile/")
async def profile_aliases():
    """Алиасы для профиля."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/ui/profile", status_code=301)


# ─────────────────────────────────────────────────────────────────────────
# Health
# ─────────────────────────────────────────────────────────────────────────
# Weekly идёт раз в 7 дней; 9 дней = один пропущенный прогон плюс запас на
# понедельник, пришедшийся на выходные провайдера.
L3_STALL_DAYS = 9


def _coverage_pct(covered: int, total: int) -> float | None:
    """Доля доменов с живым знанием L3, в процентах. None — доменов ещё нет."""
    if not total:
        return None
    return round(covered * 100.0 / total, 1)


@app.get("/health")
async def health():
    """Проверка здоровья всех сервисов с детализацией."""
    from app.db.postgres import get_pool
    from app.db.redis import get_redis
    from app.db.s3 import get_s3
    from app.services.embedder import EMBEDDING_MODEL_NAME, get_embedding_provider, is_embedding_degraded
    from app.services.llm_client import get_circuit_states
    from app.services.metrics import get_llm_stats, update_layer_size

    status = {"postgres": "ok", "redis": "ok", "minio": "ok"}
    layers = {}
    db_size_mb = 0
    deep = {}  # deep-health probes per layer (sprint task #4)

    # ─── Postgres: count + last_consolidation timestamps + query timing ──
    try:
        t0 = time.monotonic()
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("SELECT 1")
            # Считаем ЖИВЫЕ записи, а не все строки. У L3 мягкое удаление
            # (effective_to), и без фильтра счётчик показывал вычищенное как
            # действующее: на 17.08 инструментов 2959 против 157 настоящих,
            # знаний 373 против 284. Эта же цифра уходит на главную страницу
            # и в gauge cognitive_layer_records, то есть врал и мониторинг.
            # У L1/L2/L4 мягкого удаления нет — там COUNT(*) верен.
            for layer, table, only_active in [
                ("l1", "l1_raw_events", False), ("l2", "l2_daily_buffers", False),
                ("l3_knowledge", "l3_master_knowledge", True),
                ("l3_tools", "l3_tools_registry", True),
                ("l4", "l4_snapshots", False),
            ]:
                where = " WHERE effective_to IS NULL" if only_active else ""
                count = await conn.fetchval(f"SELECT COUNT(*) FROM {table}{where}")
                update_layer_size(layer, "all", count or 0)
                layers[layer] = count or 0
            db_size = await conn.fetchval("SELECT pg_database_size(current_database())")
            db_size_mb = round((db_size or 0) / (1024 * 1024), 2)
            # Deep: timestamps of last L2/L3 consolidation
            last_l2 = await conn.fetchval("SELECT MAX(date) FROM l2_daily_buffers")
            last_l3 = await conn.fetchval("SELECT MAX(created_at) FROM l3_master_knowledge")
            last_l4 = await conn.fetchval("SELECT MAX(created_at) FROM l4_snapshots")
            deep["postgres_query_ms"] = round((time.monotonic() - t0) * 1000, 1)
            deep["last_l2_buffer"] = last_l2.isoformat() if last_l2 else None
            deep["last_l3_knowledge"] = last_l3.isoformat() if last_l3 else None
            deep["last_l4_snapshot"] = last_l4.isoformat() if last_l4 else None

            # ── Consolidation staleness alert ────────────────────────────────
            # Signal that silently missed the June-2026 3-week L1→L2 stall.
            # Warn ONLY when L2 lags >48h AND enough unconsolidated L1 is waiting
            # to justify a daily run — low activity alone (the curator legitimately
            # skips days under min_events_for_daily) must NOT trip the alert.
            unprocessed_l1 = await conn.fetchval(
                "SELECT COUNT(*) FROM l1_raw_events WHERE processed_to_l2 = FALSE"
            )
            deep["l1_unprocessed"] = unprocessed_l1 or 0
            # Разбивка очереди по доменам — видно, какой хвост тает, а какой
            # застрял (обещано ревьюеру AI-CRM при разборе застоя). Только
            # верхушка: длинный хвост из десятков доменов по 1 событию сам по
            # себе не диагностичен, а ответ /health раздувает.
            if (unprocessed_l1 or 0) > 0:
                backlog_rows = await conn.fetch(
                    """
                    SELECT domain, COUNT(*) AS cnt, MIN(timestamp)::date AS oldest
                      FROM l1_raw_events WHERE processed_to_l2 = FALSE
                     GROUP BY domain ORDER BY cnt DESC LIMIT 5
                    """
                )
                deep["l1_backlog_top"] = [
                    {"domain": r0["domain"], "count": r0["cnt"],
                     "oldest": r0["oldest"].isoformat() if r0["oldest"] else None}
                    for r0 in backlog_rows
                ]
            # ── Покрытие доменов знанием L3 ──────────────────────────────────
            # Домены, где накоплен опыт (L1), против тех, где из него уже выведено
            # ЖИВОЕ знание L3 (effective_to IS NULL). Низкий процент = опыт копится,
            # но в знание не превращается: recall по такому домену вернёт пусто, а
            # это неотличимо от «в памяти ничего нет».
            try:
                cov = await conn.fetchrow(
                    """
                    SELECT COUNT(*) AS total,
                           COUNT(*) FILTER (WHERE has_l3) AS covered
                      FROM (
                            SELECT d.domain,
                                   EXISTS (SELECT 1 FROM l3_master_knowledge k
                                            WHERE k.domain = d.domain
                                              AND k.effective_to IS NULL) AS has_l3
                              FROM (SELECT DISTINCT domain FROM l1_raw_events) d
                           ) t
                    """
                )
                total_domains = (cov["total"] if cov else 0) or 0
                covered_domains = (cov["covered"] if cov else 0) or 0
                deep["l3_domains_total"] = total_domains
                deep["l3_domains_covered"] = covered_domains
                deep["l3_coverage_pct"] = _coverage_pct(covered_domains, total_domains)
            except Exception as e:  # noqa: BLE001 — метрика не должна ронять /health
                log_event("debug", "l3 coverage probe failed", error=type(e).__name__)

            if last_l2:
                # Считаем от МОМЕНТА создания буфера, а не от полуночи его даты.
                # l2_daily_buffers.date — это дата среза (без времени), поэтому
                # прежний расчёт давал «отставание 18ч» сразу после успешного
                # прогона в 18:00 — метрика пугала, хотя конвейер только что
                # отработал. created_at отражает реальность; на порог 48ч это
                # влияет в безопасную сторону (значение уменьшилось).
                last_l2_at = await conn.fetchval(
                    "SELECT MAX(created_at) FROM l2_daily_buffers"
                )
                l2_dt = last_l2_at or datetime(
                    last_l2.year, last_l2.month, last_l2.day, tzinfo=timezone.utc
                )
                if l2_dt.tzinfo is None:
                    l2_dt = l2_dt.replace(tzinfo=timezone.utc)
                lag_h = (datetime.now(timezone.utc) - l2_dt).total_seconds() / 3600
                deep["l2_staleness_hours"] = round(lag_h, 1)
                deep["consolidation_stalled"] = bool(
                    lag_h > 48 and (unprocessed_l1 or 0) >= settings.min_events_for_daily
                )
            else:
                deep["l2_staleness_hours"] = None
                deep["consolidation_stalled"] = False
            if deep["consolidation_stalled"]:
                log_event(
                    "warning",
                    "consolidation stalled: L2 lagging with unconsolidated L1 waiting",
                    l2_staleness_hours=deep["l2_staleness_hours"],
                    l1_unprocessed=deep["l1_unprocessed"],
                    min_events_for_daily=settings.min_events_for_daily,
                )
            # ── Застой L2→L3 ─────────────────────────────────────────────────
            # Сигнал, которого не было 02.11.2026: weekly-куратор упал на всех
            # доменах (DeepSeek недоступен), L3 не менялся 8 дней, а /health
            # говорил consolidation_stalled=false — он смотрит только L1→L2.
            # Застой = L3 старше порога И после него появились L2-буферы (есть
            # что сворачивать); тихая неделя без буферов — не застой.
            try:
                l3_age_days = None
                buffers_after_l3 = 0
                if last_l3:
                    l3_dt = last_l3 if last_l3.tzinfo else last_l3.replace(tzinfo=timezone.utc)
                    l3_age_days = round(
                        (datetime.now(timezone.utc) - l3_dt).total_seconds() / 86400, 1
                    )
                    buffers_after_l3 = await conn.fetchval(
                        "SELECT COUNT(*) FROM l2_daily_buffers WHERE created_at > $1",
                        l3_dt,
                    ) or 0
                deep["l3_staleness_days"] = l3_age_days
                deep["l2_buffers_since_l3"] = buffers_after_l3
                deep["l3_stalled"] = bool(
                    l3_age_days is not None
                    and l3_age_days > L3_STALL_DAYS
                    and buffers_after_l3 >= settings.min_l2_repetitions_for_l3
                )
                try:
                    from app.worker import RETRY_KEY_WEEKLY, _retry_queue_pending
                    deep["weekly_retry_pending"] = sorted(
                        await _retry_queue_pending(RETRY_KEY_WEEKLY)
                    )
                except Exception:  # noqa: BLE001
                    deep["weekly_retry_pending"] = []
                if deep["l3_stalled"]:
                    log_event(
                        "warning",
                        "L3 stalled: weekly consolidation produced nothing while L2 buffers waited",
                        l3_staleness_days=l3_age_days,
                        l2_buffers_since_l3=buffers_after_l3,
                        weekly_retry_pending=deep["weekly_retry_pending"],
                    )
            except Exception as e:  # noqa: BLE001 — метрика не должна ронять /health
                log_event("debug", "l3 staleness probe failed", error=type(e).__name__)
            # Новое: счётчики аккаунтов/сессий (если таблицы созданы 0003-миграцией)
            try:
                accs = await conn.fetchval("SELECT COUNT(*) FROM accounts WHERE deleted_at IS NULL")
                sess = await conn.fetchval(
                    "SELECT COUNT(*) FROM sessions WHERE NOT revoked AND expires_at > NOW()"
                )
                deep["accounts_active"] = accs or 0
                deep["sessions_active"] = sess or 0
            except Exception:
                deep["accounts_active"] = None  # таблицы ещё не созданы (до миграции 0003)
    except Exception as e:
        status["postgres"] = str(e)

    # ─── Redis: ping + RediSearch index existence ─────────────────────────
    try:
        t0 = time.monotonic()
        r = await get_redis()
        await r.ping()
        deep["redis_ping_ms"] = round((time.monotonic() - t0) * 1000, 1)
        try:
            from app.db.redis import get_redis_raw
            raw = await get_redis_raw()
            info = await raw.execute_command("FT.INFO", "idx:operative")
            deep["redis_index_ok"] = info is not None
        except Exception as e:
            deep["redis_index_ok"] = False
            deep["redis_index_error"] = str(e)[:100]
    except Exception as e:
        status["redis"] = str(e)

    # ─── MinIO: bucket exists + can list ──────────────────────────────────
    try:
        t0 = time.monotonic()
        s3 = get_s3()
        bucket_ok = s3.bucket_exists(settings.s3_bucket)
        deep["minio_bucket_ok"] = bool(bucket_ok)
        deep["minio_query_ms"] = round((time.monotonic() - t0) * 1000, 1)
    except Exception as e:
        status["minio"] = str(e)

    # ─── Email backend health (легковесная проверка, без отправки) ───────
    try:
        deep["email_backend"] = settings.email_backend
        deep["email_smtp_configured"] = bool(settings.smtp_host and (
            settings.email_backend == "stdout" or
            (settings.smtp_user and settings.smtp_password)
        ))
    except Exception:
        pass

    # ─── Disk free (host volume; container sees /backups if mounted) ──────
    try:
        import shutil
        usage = shutil.disk_usage("/")
        deep["disk_free_gb"] = round(usage.free / (1024**3), 2)
        deep["disk_used_pct"] = round(usage.used / usage.total * 100, 1)
    except Exception as e:
        deep["disk_error"] = str(e)[:100]

    # KNN деградирован если fastembed упал и embed_text() ушёл в hash-fallback.
    # В этом состоянии семантический поиск возвращает мусор; /health обязан
    # сигналить это в healthy=false, иначе monitoring молча проспит инцидент.
    embedding_degraded = is_embedding_degraded()
    all_ok = all(v == "ok" for v in status.values()) and not embedding_degraded

    uptime_seconds = 0
    if _start_time:
        uptime_seconds = round(
            (datetime.now(timezone.utc) - _start_time).total_seconds()
        )

    return {
        "healthy": all_ok,
        "version": __version__,
        "services": status,
        "layers": layers,
        "db_size_mb": db_size_mb,
        "uptime_seconds": uptime_seconds,
        "llm": get_llm_stats(),
        "llm_circuit_breakers": get_circuit_states(),
        "deep": deep,
        "embedding": {
            "model": EMBEDDING_MODEL_NAME,
            "provider": get_embedding_provider(),
            "degraded": embedding_degraded,
        },
        "system": {
            "python": sys.version,
            "platform": sys.platform,
        },
    }
