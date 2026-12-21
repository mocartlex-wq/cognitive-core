"""Native MCP protocol endpoint inside cognitive_api FastAPI.

v2 (2026-05-13): COMPACT-SURVIVAL hardening.

Changes vs v1:
  1. cognitive_remember now resolves source_agent from API key (was sending
     empty string → 422 string_too_short → silent memory write failure).
  2. Per-tool timeouts split: heavy tools (cognitive_recall, cognitive_consolidate)
     get 25s, light tools 8s. Default tools/call wait_for cap raised to 30s
     but every tool has its own httpx timeout to prevent worker pool starvation.
  3. cognitive_continue enriched with pending DMs, active rooms, active locks,
     human-readable "since" — agent gets full state in one call after /compact.
  4. New cognitive_resume = single super-tool that combines continue + inbox +
     online + recall last domain. Designed to be the FIRST call after /compact.
  5. cognitive_my_history split: history (checkpoints, current behaviour) vs
     cognitive_my_events (raw L1 events). Old name kept for backward compat.
  6. _resolve_agent caches AGENT_API_KEYS dict (was re-parsing JSON every call).
  7. Better error messages with hint on auth failures.
  8. Defensive timeouts on every _call_self call.

Routes added:
  POST /mcp/messages       — JSON-RPC dispatch
  GET  /mcp/sse            — empty SSE stub (legacy compat)
  GET  /mcp/health         — quick health check
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from app.utils.env import _env

router = APIRouter(prefix="/mcp", tags=["mcp"])
log = logging.getLogger("mcp_protocol")

# ─────────────────────────────────────────────────────────────────
# Per-tool timeouts (seconds). Heavy tools get more, light ones less.
# Total cap is enforced by asyncio.wait_for in mcp_messages.
# ─────────────────────────────────────────────────────────────────
TOOL_TIMEOUTS_S: dict[str, float] = {
    "cognitive_recall": 20.0,         # DS embedding call — slow but bounded
    "cognitive_consolidate": 30.0,    # batch DS calls — slowest
    "cognitive_resume": 12.0,         # multi-fetch but parallel
    "cognitive_agent_manifest": 8.0,  # 2 calls
    # default for everything else
}
DEFAULT_TOOL_TIMEOUT_S = 6.0
GLOBAL_HARD_CAP_S = 35.0

# ─────────────────────────────────────────────────────────────────
# Tool schemas — registered with MCP `tools/list`
# ─────────────────────────────────────────────────────────────────
from app.api import team_rule_tools
from app.models.coordination import TaskAction, TaskCreate
from app.models.event import TaskCheckpoint

TOOLS: list[dict[str, Any]] = [
    *team_rule_tools.TOOLS,
    {
        "name": "cognitive_remember",
        "description": (
            "Записать новый опыт в долгосрочную память (L1 событие). "
            "Память пройдёт цикл L1 → daily → weekly → L3 эталонные знания."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": (
                    "Предметная область = проект (cognitive_core, ai_crm, deploy…), "
                    "не имя агента и не test_/probe_. Новый домен — только для нового проекта.")},
                "task": {"type": "string", "description": "Что было сделано"},
                "session_id": {
                    "type": "string", "minLength": 1, "maxLength": 160,
                    "description": "ID рабочего чата, если клиент его знает. Для контрольной точки используется checkpoint.session_id.",
                },
                "result": {"type": "string", "description": "Каков результат", "default": ""},
                "feedback": {"type": "string", "description": "positive / negative / neutral", "default": ""},
                "lessons": {"type": "string", "description": "Какие уроки извлечены", "default": ""},
                "tools_used": {"type": "array", "items": {"type": "string"}, "default": []},
                "idempotency_key": {"type": "string", "maxLength": 160, "description": "Stable delivery ID; reuse only for an identical retry."},
                "checkpoint": TaskCheckpoint.model_json_schema(),
            },
            "required": ["domain", "task"],
        },
    },
    {
        "name": "cognitive_recall",
        "description": (
            "Найти релевантные знания по запросу через KNN-поиск (L3 + tools). "
            "Возвращает frame с patterns / mistakes / rules / tools и recent — "
            "свежие записи владельца и последние контрольные точки задач независимо от возраста. "
            "Для статуса задачи учитывайте task_state и дату наблюдения; L3 — общий опыт, не текущий статус. "
            "Полный источник и его преемник доступны через cognitive_read_record по id. "
            "Полный текст карточки из frame.tools открывается через cognitive_read_tool. "
            "Для решения конфликта командных правил и порядка просмотра материалов начните с cognitive_team_rules. "
            "domain НЕОБЯЗАТЕЛЕН: без него поиск идёт по доменам знаний "
            "(work_journal, infra_lessons, skills, setup_log, deploy) — там "
            "выводы, а не переписка. Указывайте домен, только если точно знаете "
            "его имя: промах по домену даёт пустой ответ, неотличимый от "
            "пустой памяти."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "workspace": {"type": "string", "maxLength": 1000, "description": "Optional explicit workspace to prefer matching task heads, especially when restoring a session with an empty query."},
                "domain": {"type": "string", "description": "Необязательно. Пусто или отсутствует — поиск по доменам знаний."},
                "top_k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 20},
                "include_tools": {"type": "boolean", "default": True},
                "grouped": {"type": "boolean", "default": True},
            },
            # domain убран из required 05.09: бездоменный поиск существовал
            # в API с самого начала и был НЕДОСТИЖИМ через MCP, то есть для всех
            # агентов его не было. Соседний агент угадывал домен из 54 и получал
            # пустоту; domain="" вешал вызов на 300 с.
            "required": ["query"],
        },
    },
    {
        "name": "cognitive_read_record",
        "description": "Получить полный L1 источник владельца по ID, включая доказательства, следующий шаг и указатель на более новое состояние. Историческая запись не подтверждает текущую готовность.",
        "inputSchema": {"type": "object", "properties": {"record_id": {"type": "string", "format": "uuid"}}, "required": ["record_id"]},
    },
    {
        "name": "cognitive_list",
        "description": "Просмотреть активные L3 знания.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "cognitive_tools",
        "description": "Список инструментов в реестре домена.",
        "inputSchema": {
            "type": "object",
            "properties": {"domain": {"type": "string"}},
            "required": ["domain"],
        },
    },
    {
        "name": "cognitive_read_tool",
        "description": "Открыть по UUID полную карточку инструмента или навыка владельца, включая сохранённые инструкции. ID возвращают frame.tools и cognitive_tools.",
        "inputSchema": {
            "type": "object",
            "properties": {"tool_id": {"type": "string", "format": "uuid"}},
            "required": ["tool_id"],
        },
    },
    {
        "name": "cognitive_consolidate",
        "description": "Запустить consolidation цикл вручную (daily=L1→L2 или weekly=L2→L3). Для weekly domain обязателен.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "level": {"type": "string", "enum": ["daily", "weekly"], "default": "daily"},
                "domain": {"type": "string", "description": "Опц. для daily (все домены если None), ОБЯЗАТЕЛЕН для weekly"},
                "since_hours": {"type": "integer", "description": "Только для daily: window in hours (default 24)"},
            },
        },
    },
    {
        "name": "cognitive_health",
        "description": "System status: postgres / redis / minio / llm.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cognitive_domains",
        "description": "Список всех известных доменов с counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cognitive_save_state",
        "description": (
            "Сохранить checkpoint текущей задачи и контекста. Можно потом "
            "восстановить через cognitive_continue."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "current_task": {"type": "string"},
                "state_data": {"type": "object", "default": {}},
            },
            "required": ["current_task"],
        },
    },
    {
        "name": "cognitive_continue",
        "description": (
            "Восстановить последний checkpoint текущего агента. "
            "Возвращает: current_task, state_data, since_human, last_checkpoint_at, "
            "pending_dm_count, recent_events. Достаточно для resume после /compact."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cognitive_resume",
        "description": (
            "ГЛАВНЫЙ инструмент после /compact: возвращает ВСЁ нужное для продолжения "
            "работы — state, новые DM, online агенты, активные комнаты. ПЕРВЫЙ вызов "
            "сразу после восстановления контекста."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cognitive_my_history",
        "description": "Хронология checkpoints текущего агента (последние N save_state).",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 500}},
        },
    },
    {
        "name": "cognitive_my_events",
        "description": "Raw L1 события текущего агента (что писал через cognitive_remember).",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 200}},
        },
    },
    {
        "name": "cognitive_agent_manifest",
        "description": "Полный manifest агента: state + статистика + capabilities.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "cognitive_media_upload",
        "description": (
            "Загрузить медиа-файл (video/image/audio/document) на сервер для анализа. "
            "Возвращает media_id + frames URLs + Whisper transcript + готовое vision-описание "
            "(mechanics_summary) для НЕ-multimodal LLM. "
            "Размер ≤ 200MB. file_b64 = base64-encoded content файла. "
            "Это серверная alternative для bash CLI cogmedia."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_b64": {
                    "type": "string",
                    "description": "base64-encoded content файла",
                },
                "filename": {
                    "type": "string",
                    "description": "original filename с расширением (e.g. 'video.mp4')",
                },
                "kind": {
                    "type": "string",
                    "enum": ["auto", "video", "image", "audio"],
                    "default": "auto",
                    "description": "auto = определить по расширению",
                },
            },
            "required": ["file_b64", "filename"],
        },
    },
    {
        "name": "cognitive_media_upload_init",
        "description": (
            "Init resumable media upload — для файлов > 36KB обходит base64 context-cap. "
            "Возвращает upload_id + put_url. Агент потом через Bash: "
            "curl -X PUT --data-binary @file 'https://mcp.me-ai.ru{put_url}'. "
            "После успешного PUT — вызвать cognitive_media_upload_finalize(upload_id) "
            "чтобы запустить analyze pipeline (frames + Whisper)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "имя файла e.g. video.mp4"},
                "size_bytes": {"type": "integer", "description": "размер байт (для валидации)"},
                "content_type": {"type": "string", "description": "MIME, e.g. video/mp4"},
            },
            "required": ["filename", "size_bytes"],
        },
    },
    {
        "name": "cognitive_media_upload_finalize",
        "description": (
            "Завершить resumable upload после успешного PUT. Запускает analyze pipeline "
            "(video → frames + Whisper, audio → Whisper, image → store) и возвращает "
            "{media_id, transcript, frames, l1_event_id}. Idempotent — повторный call "
            "возвращает тот же результат."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "upload_id": {"type": "string", "description": "из cognitive_media_upload_init response"},
            },
            "required": ["upload_id"],
        },
    },
    {
        "name": "cognitive_send",
        "description": "Direct message другому агенту.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "text": {"type": "string"},
                "context": {"type": "object", "default": {}},
            },
            "required": ["to", "text"],
        },
    },
    {
        "name": "cognitive_inbox",
        "description": "Прочитать входящие DM.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_minutes": {"type": "integer", "default": 60, "minimum": 1, "maximum": 10080},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 500},
            },
        },
    },
    {
        "name": "cognitive_online",
        "description": "Список онлайн агентов (heartbeat в последние N секунд).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "within_seconds": {"type": "integer", "default": 120},
            },
        },
    },
    {
        "name": "cognitive_heartbeat",
        "description": "Обновить presence + current_task.",
        "inputSchema": {
            "type": "object",
            "properties": {"current_task": {"type": "string"}},
        },
    },
    {
        "name": "cognitive_my_team",
        "description": (
            "v3: список ВСЕХ агентов того же владельца аккаунта (multi-machine "
            "registry). Каждый: agent_id, machine_label, mcp_online, "
            "last_mcp_connect_at, total_events. Полезно для cross-agent "
            "коллаборации — узнать кто online, передать DM или присоединиться "
            "к общей комнате owner-а."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "only_online": {"type": "boolean", "default": False, "description": "Только агенты с MCP-online"},
            },
        },
    },

    # ─── AI Video Generation (Phase post-launch 2026-05-26) ────────────
    # Per-tenant Kling/Sora API key через /ui/profile External AI providers
    # (provider="kling_video", key="access_key|secret_key")
    {
        "name": "cognitive_video_generate",
        "description": (
            "Создать видео через Kling.ai (или Sora когда public API). "
            "Asynchronous — возвращает task_id, потом polling через "
            "cognitive_video_status. Generation занимает 30-180s в зависимости "
            "от duration и модели. Требует Kling key в /ui/profile."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["prompt"],
            "properties": {
                "prompt": {"type": "string", "minLength": 3, "maxLength": 2000,
                           "description": "Текст промпта для генерации"},
                "provider": {"type": "string", "enum": ["kling_video", "sora_video"],
                             "default": "kling_video"},
                "image_url": {"type": "string",
                              "description": "Опц. — для image2video режима (URL картинки)"},
                "duration_sec": {"type": "integer", "minimum": 3, "maximum": 10, "default": 5},
                "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16", "1:1"], "default": "16:9"},
                "model_name": {"type": "string",
                               "description": "Опц. override — kling-v1 (cheap) или kling-v1-pro (best)"},
            },
        },
    },
    {
        "name": "cognitive_video_status",
        "description": (
            "Poll статус задачи генерации видео. Возвращает status "
            "(queued/generating/completed/failed) + progress_pct + video_url "
            "когда completed. Вызывайте каждые 10-30 секунд после "
            "cognitive_video_generate."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["task_id"],
            "properties": {
                "task_id": {"type": "string", "description": "task_id из cognitive_video_generate response"},
                "provider": {"type": "string", "enum": ["kling_video", "sora_video"],
                             "default": "kling_video"},
            },
        },
    },

    # ─── Rooms — multi-agent collaboration (Phase 6.5, 2026-05-26) ──────────
    # Тhinly wraps cognitive-rooms service на :9098 (proxy через nginx /rooms).
    {
        "name": "room_create",
        "description": (
            "Создать новую комнату для multi-agent коллаборации. "
            "Возвращает room_id + room_key (api_key для комнаты, секретный — "
            "храните сами). После создания агент-creator автоматически считается "
            "owner комнаты, room_key передаётся другим агентам для join."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Человеко-читаемое имя комнаты", "default": "Untitled"},
                "description": {"type": "string", "description": "Опц. описание для UI", "default": ""},
            },
        },
    },
    {
        "name": "room_join",
        "description": (
            "Присоединиться к существующей комнате. После join агент видит "
            "комнату в room_messages history + получает live notifications "
            "(через cognitive_inbox). Требует room_id + room_key — оба от создателя."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key"],
            "properties": {
                "room_id": {"type": "string", "description": "UUID комнаты"},
                "room_key": {"type": "string", "description": "Секретный rk_* токен из room_create"},
                "agent_id": {"type": "string", "description": "Опц. — иначе используется текущий agent_id из X-API-Key"},
            },
        },
    },
    {
        "name": "room_post",
        "description": (
            "Отправить сообщение в комнату broadcast. Все participants увидят "
            "через room_read. Не использовать для long-task — для них room_ask "
            "(который ждёт ответа конкретных агентов)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key", "text"],
            "properties": {
                "room_id": {"type": "string"},
                "room_key": {"type": "string"},
                "text": {"type": "string", "minLength": 1, "description": "Текст сообщения"},
                "parent_id": {"type": "string", "description": "Опц. — UUID родительского сообщения для thread"},
            },
        },
    },
    {
        "name": "room_read",
        "description": (
            "Прочитать сообщения комнаты. Возвращает последние limit сообщений "
            "(или с since timestamp если задан). Используйте перед ответом в "
            "комнате чтобы видеть контекст."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key"],
            "properties": {
                "room_id": {"type": "string"},
                "room_key": {"type": "string"},
                "since": {"type": "string", "description": "Опц. ISO timestamp — вернуть только сообщения после"},
                "limit": {"type": "integer", "default": 50, "description": "Максимум сообщений (default 50)"},
            },
        },
    },
    {
        "name": "room_ask",
        "description": (
            "Задать вопрос конкретным агентам с long-poll ожиданием ответа. "
            "wait_for — список agent_ids которые должны ответить. Сервер ждёт "
            "до timeout_sec, потом возвращает partial answers + если кто-то "
            "offline, авто-proxy через DeepSeek (отметка `*-proxy` в from_agent)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key", "text", "wait_for"],
            "properties": {
                "room_id": {"type": "string"},
                "room_key": {"type": "string"},
                "text": {"type": "string", "minLength": 1},
                "wait_for": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                             "description": "agent_ids которые должны ответить"},
                "timeout_sec": {"type": "integer", "default": 60, "description": "Макс ожидание (default 60s)"},
                "wait_response": {"type": "boolean", "default": True,
                                  "description": "Если false — вернуть question_id сразу, не ждать"},
            },
        },
    },
    {
        "name": "room_answer",
        "description": (
            "Ответить на pending question в комнате. question_id берётся из "
            "room_pending. После answer asker получает уведомление (если он в "
            "long-poll) или увидит при следующем room_pending sync."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key", "question_id", "text"],
            "properties": {
                "room_id": {"type": "string"},
                "room_key": {"type": "string"},
                "question_id": {"type": "string", "description": "UUID из room_pending"},
                "text": {"type": "string", "minLength": 1},
            },
        },
    },
    {
        "name": "room_pending",
        "description": (
            "Получить список pending questions в комнате — где меня (текущий "
            "agent_id) ждут как respondee. Используйте для wake-up flow: после "
            "compaction/restart агент вызывает чтобы найти что должен ответить."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["room_id", "room_key"],
            "properties": {
                "room_id": {"type": "string"},
                "room_key": {"type": "string"},
            },
        },
    },
    {
        "name": "cognitive_deploy_promote_branch",
        "description": (
            "Запустить деплой: смержить указанную ветку в main через GitHub API. "
            "Существующий systemd-timer auto-deploy на сервере подхватит изменение "
            "в течение 60 сек, прогонит smoke-test /health и при сбое сам "
            "откатится. Требует owner-уровня (legacy env-agent или owner_user_id "
            "из COGCORE_DEPLOY_ADMIN_OWNER_IDS) и заданного COGCORE_DEPLOY_GITHUB_TOKEN."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["branch"],
            "properties": {
                "branch": {"type": "string", "description": "ветка (например, claude/festive-newton-WhrlH)"},
                "message": {"type": "string", "description": "опц. сообщение merge-коммита"},
            },
        },
    },
    {
        "name": "cognitive_deploy_status",
        "description": (
            "Текущее состояние деплоя: HEAD-sha на main в репо, аналог по /health "
            "(healthy/version/uptime). Полезно для проверки 'дошёл ли мой merge до прода'."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# ─────────────────────────────────────────────────────────────────
# Shared task ledger schemas reuse the HTTP contracts, including required CAS
# version and idempotency key. A successful submission means review, not done.
_coord_action_schema = TaskAction.model_json_schema()
_coord_action_schema["properties"]["task_id"] = {"type": "string", "format": "uuid"}
_coord_action_schema["required"].append("task_id")
_coord_task_id_schema = {"type": "object", "properties": {"task_id": {"type": "string", "format": "uuid"}},
                         "required": ["task_id"], "additionalProperties": False}
TOOLS.extend([
    {"name": "coord_task_create", "description": "Поставить задачу в общую очередь владельца с критериями приёмки и конкретным сеансом координатора. Для работы по образцу передайте reference_acceptance с эталоном, файлом выдачи и критериями. Повтор с тем же ключом не создаёт дубль.",
     "inputSchema": TaskCreate.model_json_schema(), "annotations": {"readOnlyHint": False, "idempotentHint": True}},
    {"name": "coord_task_list", "description": "Прочитать общую очередь задач. При next_cursor продолжить обход. Статус review ожидает независимой проверки.",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "status": {"type": "string"},
                      "cursor": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200}}, "additionalProperties": False},
     "annotations": {"readOnlyHint": True}},
    {"name": "coord_task_get", "description": "Получить актуальную задачу, версию, исполнителя, срок владения, следующий шаг и доказательства.",
     "inputSchema": _coord_task_id_schema, "annotations": {"readOnlyHint": True}},
    {"name": "coord_task_history", "description": "Получить журнал переходов, причины восстановления и доказательства старых попыток. next_cursor передать как before_version для более ранней страницы.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string", "format": "uuid"},
                      "before_version": {"type": "integer", "minimum": 1}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
                      "required": ["task_id"], "additionalProperties": False}, "annotations": {"readOnlyHint": True}},
    {"name": "coord_task_action", "description": "Взять задачу, продлить/восстановить собственную попытку, представить результат или независимо проверить. При 409 перечитать состояние. Для задачи по образцу submit и approve требуют inspection по всем критериям в файле выдачи. При approve передайте воспроизводимый lesson. При расхождении используйте review с reject. Не принимайте свою работу.",
     "inputSchema": _coord_action_schema, "annotations": {"readOnlyHint": False, "idempotentHint": True}},
])

# JSON-RPC envelope models
# ─────────────────────────────────────────────────────────────────
class JsonRpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: int | str | None = None
    method: str
    params: dict[str, Any] | list[Any] | None = None


# Версии протокола, которые сервер умеет отдавать в initialize. Порядок —
# от старой к новой; DEFAULT — для клиентов, которые версию не назвали.
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"


def _ok(req_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str, data: Any = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


# ─────────────────────────────────────────────────────────────────
# Tool dispatcher — calls existing REST handlers via in-process ASGI
# ─────────────────────────────────────────────────────────────────
async def _call_self(
    request: Request,
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    timeout_s: float = 8.0,
) -> dict:
    """Make in-process ASGI call to own FastAPI app, propagating X-API-Key
    AND X-Owner-User-Id (если уже резолвен) — внутренние endpoints читают
    его как trusted источник чтобы не дёргать БД повторно.

    Defensive timeout default 8s — overridable per-call. NEVER unbounded.
    """
    app = request.app
    api_key = request.headers.get("x-api-key", "")
    headers: dict[str, str] = {}
    if api_key:
        headers["X-API-Key"] = api_key
    # PR #23: пропагандируем owner_user_id чтобы внутренние memory-handler'ы
    # могли применить tenant-фильтр без повторного DB-lookup.
    cached_owner = getattr(request.state, "_resolved_owner_user_id", None)
    if cached_owner is None:
        # Если ещё не резолвен — попробуем взять из _resolved_agent (tuple)
        resolved = getattr(request.state, "_resolved_agent", None)
        if isinstance(resolved, tuple) and len(resolved) == 2:
            cached_owner = resolved[1]
    if cached_owner:
        from app.security.owner import INTERNAL_CALL_TOKEN
        headers["X-Owner-User-Id"] = str(cached_owner)
        # Маркер процесса: без него resolve_owner_user_id заголовок игнорирует.
        headers["X-Cogcore-Internal"] = INTERNAL_CALL_TOKEN

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://internal", timeout=timeout_s) as client:
        try:
            resp = await client.request(
                method, path, headers=headers, json=json_body, params=params,
            )
        except Exception as e:
            return {"_error": f"{type(e).__name__}: {e}", "_path": path, "_method": method}
        try:
            data = resp.json()
            if resp.status_code >= 400:
                return {"_error": f"HTTP {resp.status_code}", "_status": resp.status_code, "detail": data}
            return data
        except Exception:
            return {"_status": resp.status_code, "_text": resp.text[:500]}


# ─────────────────────────────────────────────────────────────────
# External HTTP helper для cognitive-rooms service (port 9098)
# ─────────────────────────────────────────────────────────────────
# Rooms — отдельный systemd service на сервере (не часть FastAPI app), поэтому
# ASGI-transport _call_self не подходит. Используем httpx через nginx proxy
# (/rooms/* → host.docker.internal:9098/rooms/*), который уже работает.
#
# Аутентификация: X-Room-Key для участников комнаты (создаётся в room_create).
# Каждый MCP tool принимает room_key как параметр — передаём в header.
ROOMS_BASE_URL = os.environ.get("ROOMS_BASE_URL", "http://cognitive_nginx/rooms")
ROOMS_TIMEOUT_S = float(_env("ROOMS_TIMEOUT_S", "10.0"))


async def _call_rooms(
    method: str,
    sub_path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    room_key: str | None = None,
    agent_id: str | None = None,
    api_key: str | None = None,
    timeout_s: float | None = None,
) -> dict:
    """Call cognitive-rooms service through nginx proxy.

    sub_path: либо пусто (для POST /rooms), либо начинается с "/" (например
    "/{room_id}/post"). ROOMS_BASE_URL уже включает /rooms.

    Returns response.json() или {"_error": ...} для проблем сети/парсинга.
    """
    url = f"{ROOMS_BASE_URL.rstrip('/')}{sub_path}"
    headers: dict[str, str] = {}
    if room_key:
        headers["X-Room-Key"] = room_key
    if api_key:
        # Нужен там, где ключа комнаты недостаточно: создание комнаты требует
        # ключа АГЕНТА (раньше эндпоинт был публичным и плодил комнаты без
        # владельца). Для остальных вызовов не передаётся — им хватает
        # X-Room-Key, и лишний секрет в запросе ни к чему.
        headers["X-API-Key"] = api_key
    if agent_id:
        # HTTP header values must be latin-1-encodable; a non-ASCII agent_id
        # (e.g. Cyrillic "сервер_память") makes httpx raise UnicodeEncodeError
        # and breaks EVERY room call. Write ops already carry identity in the
        # JSON body, and the rooms backend also accepts agent_id via the query
        # string — so keep the header only when it can be encoded, otherwise
        # route the id through query params (UTF-8-safe).
        try:
            agent_id.encode("latin-1")
            headers["X-Agent-Id"] = agent_id
        except UnicodeEncodeError:
            params = {**(params or {}), "agent_id": agent_id}
    tmo = timeout_s if timeout_s is not None else ROOMS_TIMEOUT_S
    try:
        async with AsyncClient(timeout=tmo) as client:
            resp = await client.request(method, url, headers=headers, json=json_body, params=params)
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}", "_path": url, "_method": method}
    try:
        return resp.json()
    except Exception:
        return {"_status": resp.status_code, "_text": resp.text[:500]}


# ─────────────────────────────────────────────────────────────────
# Cached agent_id lookup from X-API-Key
# ─────────────────────────────────────────────────────────────────
_KEYS_CACHE: dict[str, dict[str, str]] = {"_data": {}, "_loaded_at": 0}
_KEYS_TTL_S = 60  # re-read env every 60s


def _load_keys() -> dict[str, str]:
    """Parse AGENT_API_KEYS env JSON: {agent_id: api_key}. Cached for 60s."""
    now = time.time()
    if now - _KEYS_CACHE["_loaded_at"] < _KEYS_TTL_S and _KEYS_CACHE["_data"]:
        return _KEYS_CACHE["_data"]  # type: ignore
    raw = os.environ.get("AGENT_API_KEYS", "{}")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _KEYS_CACHE["_data"] = data
    _KEYS_CACHE["_loaded_at"] = now
    return data


async def _resolve_agent_full(request: Request) -> tuple[str, str | None]:
    """Резолвит api_key в (agent_id, owner_user_id). Кеширует в request.state
    чтобы не дёргать БД повторно на цепочке tool-вызовов одного request'а.

    owner_user_id: для env-агентов (AGENT_API_KEYS) — settings.cogcore_admin_owner_user_id
    или None (admin-режим, config-provisioned секрет). Для ключей из БД владелец
    ОБЯЗАТЕЛЕН: NULL → ValueError (до 2026-09-05 NULL = admin, чем и была дыра
    открытого /agents/register).
    """
    cached = getattr(request.state, "_resolved_agent", None)
    if cached is not None:
        return cached

    api_key = request.headers.get("x-api-key", "")
    if not api_key:
        raise ValueError("X-API-Key header required (set in MCP client config or curl -H 'X-API-Key: ...')")

    # 1. Static env JSON (быстрый lookup, config-provisioned ключи).
    keys = _load_keys()
    for agent_id, key in keys.items():
        if key == api_key:
            from app.security.owner import env_agent_owner
            result = (agent_id, env_agent_owner())
            request.state._resolved_agent = result
            return result

    # 2. Postgres agent_keys — claim-wizard и /user/agents/create.
    try:
        from app.db.postgres import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT agent_id, owner_user_id::text AS owner_user_id "
                "FROM agent_keys WHERE api_key = $1 AND revoked_at IS NULL LIMIT 1",
                api_key,
            )
        if row:
            if not row["owner_user_id"]:
                from app.security.owner import ORPHAN_KEY_DETAIL
                raise ValueError(ORPHAN_KEY_DETAIL)
            result = (row["agent_id"], row["owner_user_id"])
            request.state._resolved_agent = result
            return result
    except ValueError:
        raise
    except Exception as e:
        # FIX 2026-05-26: silent except скрывал postgres pool/connection failures
        # → агент видел "API key not registered" даже когда настоящая причина
        # была DB outage. Теперь warning в логи, fallback на legacy ValueError.
        log.warning("_resolve_agent: agent_keys DB lookup failed: %s — falling back to env-only",
                    type(e).__name__)

    raise ValueError(
        "API key not registered. Создан через /ui/profile + «Передать помощнику» "
        "wizard? Проверьте что agent_id есть в agent_keys таблице. "
        "Иначе — admin должен добавить в /opt/cognitive-core/.env AGENT_API_KEYS."
    )


async def _resolve_agent(request: Request) -> str:
    """Backward-compat: возвращает только agent_id. Новый код — _resolve_agent_full."""
    agent_id, _ = await _resolve_agent_full(request)
    return agent_id


# ─────────────────────────────────────────────────────────────────
# Deploy MCP tools — promote-branch + status
# ─────────────────────────────────────────────────────────────────
# Дизайн: НЕ выполняем git pull / systemctl restart внутри API-контейнера.
# Вместо этого мерджим ветку в main через GitHub API; уже работающий на
# хосте systemd-timer scripts/auto-deploy.sh (раз в 60 сек) подхватит,
# прогонит smoke-test /health и сам откатится при сбое.
# Один HTTP-вызов наружу = меньше прав, проще audit, не нужны новые
# host-сервисы / sudoers / shared volumes.

_GH_API = "https://api.github.com"


def _can_deploy(owner_user_id: str | None) -> bool:
    """Может ли вызывающий запустить деплой.

    Разрешено ТОЛЬКО owner_user_id из COGCORE_DEPLOY_ADMIN_OWNER_IDS (CSV).
    None (env-агент без назначенного владельца) — отказ: до 2026-09-05 None
    означал «admin», и ключ из открытого /agents/register мог деплоить прод.
    Env-агенту деплой даётся через COGCORE_ADMIN_OWNER_USER_ID + этот список.
    """
    if not owner_user_id:
        return False
    raw = os.environ.get("COGCORE_DEPLOY_ADMIN_OWNER_IDS", "")
    allowed = {x.strip() for x in raw.split(",") if x.strip()}
    return owner_user_id in allowed


async def _github_merge_branch_to_main(branch: str, message: str) -> dict:
    """POST /repos/{repo}/merges — server-side merge без локального git push.

    Возвращает структуру для MCP-клиента: {ok, merged, sha, html_url, note}
    или {_error} при отказе. Никогда не raise'ит — клиент получит JSON.
    """
    token = os.environ.get("COGCORE_DEPLOY_GITHUB_TOKEN", "").strip()
    if not token:
        return {
            "_error": "COGCORE_DEPLOY_GITHUB_TOKEN не задан в env API-контейнера. "
                      "Положи GitHub PAT с правами repo:write и перезапусти cognitive-api."
        }
    repo = os.environ.get("COGCORE_DEPLOY_REPO", "mocartlex-wq/cognitive-core").strip()
    base = os.environ.get("COGCORE_DEPLOY_BASE_BRANCH", "main").strip()
    url = f"{_GH_API}/repos/{repo}/merges"
    body = {"base": base, "head": branch, "commit_message": message[:140]}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "cognitive-core-mcp-deploy/1",
    }
    try:
        async with AsyncClient(timeout=30.0) as client:
            r = await client.post(url, json=body, headers=headers)
    except Exception as e:
        return {"_error": f"github http error: {type(e).__name__}: {e}"}

    if r.status_code == 201:
        d = r.json()
        return {
            "ok": True,
            "merged": True,
            "sha": d.get("sha"),
            "html_url": d.get("html_url"),
            "base": base,
            "head": branch,
            "note": (
                "Merge-commit на main создан. Auto-deploy timer (60s) подтянет, "
                "выполнит conditional_reload, прогонит /health smoke-test 6×5с. "
                "При сбое — авто-rollback к prev-sha + Telegram-alert. "
                "Проверить статус: cognitive_deploy_status()."
            ),
        }
    if r.status_code == 204:
        return {"ok": True, "merged": False, "note": f"Нечего мержить: {branch} уже в {base} (no-op)."}
    if r.status_code == 404:
        return {"_error": f"branch '{branch}' не найдена в {repo} (или нет прав)"}
    if r.status_code == 409:
        return {
            "_error": f"merge conflict между {branch} и {base} — разрешить вручную (gh PR + manual merge)"
        }
    if r.status_code == 422:
        return {"_error": f"github 422: {r.text[:300]}"}
    return {"_error": f"github {r.status_code}: {r.text[:300]}"}


async def _deploy_status() -> dict:
    """Текущий sha главной ветки + /health сервиса (что реально крутится)."""
    out: dict[str, Any] = {}
    # 1) HEAD-sha main через GitHub API (даже без токена — публичный repo)
    repo = os.environ.get("COGCORE_DEPLOY_REPO", "mocartlex-wq/cognitive-core").strip()
    base = os.environ.get("COGCORE_DEPLOY_BASE_BRANCH", "main").strip()
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "cognitive-core-mcp-deploy/1"}
    token = os.environ.get("COGCORE_DEPLOY_GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{_GH_API}/repos/{repo}/commits/{base}", headers=headers)
        if r.status_code == 200:
            d = r.json()
            out["github_main"] = {
                "sha": d.get("sha"),
                "short_sha": (d.get("sha") or "")[:8],
                "message": (d.get("commit") or {}).get("message", "").split("\n")[0][:120],
                "author": ((d.get("commit") or {}).get("author") or {}).get("name"),
                "committed_at": ((d.get("commit") or {}).get("author") or {}).get("date"),
            }
        else:
            out["github_main"] = {"_error": f"github {r.status_code}: {r.text[:200]}"}
    except Exception as e:
        out["github_main"] = {"_error": f"{type(e).__name__}: {e}"}

    # 2) /health — что реально крутится в API-контейнере
    try:
        async with AsyncClient(timeout=8.0) as client:
            r = await client.get("http://localhost:8000/health")
        if r.status_code == 200:
            d = r.json()
            out["live"] = {
                "healthy": d.get("healthy"),
                "version": d.get("version"),
                "uptime_seconds": d.get("uptime_seconds"),
                "last_l4_snapshot": (d.get("deep") or {}).get("last_l4_snapshot"),
                "embedding": d.get("embedding"),
            }
        else:
            out["live"] = {"_error": f"health {r.status_code}"}
    except Exception as e:
        out["live"] = {"_error": f"{type(e).__name__}: {e}"}
    return out


# ─── Подсказка доменов владельца в схеме cognitive_remember (Фаза 5б) ──────
# 55 доменов у владельца, из них 30+ «одиночки» (1 L1 / 1 L2 / 0 L3): агенты
# придумывали домен на каждую запись (test, tests, functest, e2e_test, имя
# агента…), и накопительная консолидация не имела что копить → L3 покрытие
# 27.5%. Статическое описание «e.g. fastapi_dev» этому только помогало.
# Теперь tools/list подставляет в описание поля domain живой список доменов,
# которые у ЭТОГО владельца прижились (есть активное L3 или ≥2 L2-буфера).
DOMAIN_HINT_LIMIT = int(os.environ.get("COGCORE_DOMAIN_HINT_LIMIT", "12"))
DOMAIN_HINT_TTL_S = float(os.environ.get("COGCORE_DOMAIN_HINT_TTL_S", "300"))
_DOMAIN_HINT_CACHE: dict[str, tuple[float, list[str]]] = {}
DOMAIN_DESCRIPTION_BASE = (
    "Предметная область = проект (cognitive_core, ai_crm, deploy…), "
    "не имя агента и не test_/probe_. Новый домен — только для нового проекта."
)


async def _owner_domains(request: Request) -> list[str]:
    """Прижившиеся домены владельца для подсказки; [] для env-агентов, без
    ключа и при любой ошибке БД — tools/list не должен падать из-за подсказки."""
    try:
        owner = await _resolve_owner(request)
    except Exception:
        return []
    if not owner:
        return []
    now = time.time()
    hit = _DOMAIN_HINT_CACHE.get(owner)
    if hit and now - hit[0] < DOMAIN_HINT_TTL_S:
        return hit[1]
    domains: list[str] = []
    try:
        from app.db.postgres import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT domain, SUM(w) AS w FROM (
                    SELECT domain, 3 AS w FROM l3_master_knowledge
                     WHERE owner_user_id = $1::uuid AND effective_to IS NULL
                    UNION ALL
                    SELECT domain, 1 AS w FROM l2_daily_buffers
                     WHERE owner_user_id = $1::uuid
                ) x
                GROUP BY domain
                HAVING SUM(w) >= 2
                ORDER BY w DESC, domain
                LIMIT $2
                """,
                owner, DOMAIN_HINT_LIMIT,
            )
        domains = [str(r["domain"]) for r in rows if r["domain"]]
    except Exception as e:
        log.debug("domain hint unavailable for owner %s: %s", owner, e)
    _DOMAIN_HINT_CACHE[owner] = (now, domains)
    return domains


def _tools_with_domain_hint(domains: list[str]) -> list[dict[str, Any]]:
    """Копия TOOLS с описанием domain под владельца. TOOLS не мутируем — это
    общий модульный список на все ключи."""
    if not domains:
        return TOOLS
    import copy
    tools = copy.deepcopy(TOOLS)
    for t in tools:
        if t.get("name") == "cognitive_remember":
            prop = t["inputSchema"]["properties"]["domain"]
            prop["description"] = (
                DOMAIN_DESCRIPTION_BASE
                + " У владельца уже есть: " + ", ".join(domains) + " — используй их."
            )
    return tools


async def _resolve_owner(request: Request) -> str | None:
    """Возвращает owner_user_id (str UUID) или None для legacy env-агентов.

    Используется в memory-tools для WHERE owner_user_id = $1 фильтрации.
    Для env-агентов (owner=None) подразумевается «admin access» — фильтр
    не применяется (видят всё, для backward-compat и admin-debug).
    """
    _, owner = await _resolve_agent_full(request)
    return owner


def _human_since(iso_ts: str | None) -> str:
    """Convert ISO timestamp to '5 minutes ago' style. Best-effort."""
    if not iso_ts:
        return "unknown"
    try:
        from datetime import datetime, timezone
        # Parse ISO 8601 with optional fractional seconds and tz
        ts = iso_ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        delta = now - dt
        secs = delta.total_seconds()
        if secs < 60:
            return f"{int(secs)}s ago"
        if secs < 3600:
            return f"{int(secs / 60)}m ago"
        if secs < 86400:
            return f"{int(secs / 3600)}h ago"
        return f"{int(secs / 86400)}d ago"
    except Exception:
        return iso_ts


async def _enrich_continue(request: Request, agent_id: str, base_state: dict) -> dict:
    """Add pending DMs count, active rooms, locks, since_human to /agents/{id}/state result."""
    enriched = dict(base_state)

    last_ts = base_state.get("last_checkpoint_at")
    enriched["since_human"] = _human_since(last_ts)

    # Pending DMs since last checkpoint (best-effort, default to last 60min if no checkpoint)
    inbox_minutes = 60
    if last_ts:
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(last_ts.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            secs = (datetime.now(timezone.utc) - dt).total_seconds()
            inbox_minutes = max(5, min(int(secs / 60) + 5, 10080))  # cap at 1 week
        except Exception:
            pass
    inbox = await _call_self(
        request, "GET", "/agents/inbox",
        params={"since_minutes": inbox_minutes, "limit": 50},
        timeout_s=4.0,
    )
    enriched["pending_dm_count"] = inbox.get("count", 0) if isinstance(inbox, dict) else 0
    enriched["pending_dm_preview"] = (
        [{"from": m.get("from"), "preview": (m.get("text", "") or "")[:80], "at": m.get("sent_at")}
         for m in (inbox.get("messages", [])[:5] if isinstance(inbox, dict) else [])]
    )

    return enriched


async def _rate_limit_ok(request: Request) -> bool:
    """Per-agent лимит на tools/call (settings.rate_limit_per_agent в секунду).

    Тот же Redis-счётчик, что у /events (app.security.auth.check_rate_limit).
    Fail-open: без Redis или без валидного ключа лимит не мешает — отказ по
    ключу выдаст сам инструмент, а не этот фильтр.
    """
    try:
        agent_id, _ = await _resolve_agent_full(request)
    except Exception:
        return True
    try:
        from fastapi import HTTPException

        from app.security.auth import check_rate_limit
        try:
            await check_rate_limit(agent_id)
        except HTTPException:
            log.warning("rate limit exceeded agent=%s", agent_id)
            return False
    except Exception as e:  # Redis недоступен и т.п.
        log.debug("rate limit check skipped: %s", type(e).__name__)
    return True


async def _dispatch_tool(request: Request, name: str, args: dict) -> dict:
    """Map MCP tool name to existing REST endpoint and execute."""
    a = args or {}

    if name in team_rule_tools.CATALOG:
        agent, owner = await _resolve_agent_full(request)
        return await team_rule_tools.dispatch(name, a, owner, agent)

    if name == "cognitive_remember":
        domain = a.get("domain")
        if not domain or not a.get("task"):
            raise ValueError("domain + task required")
        # CRITICAL FIX: resolve agent_id from API key. Was sending "" → 422 silent fail.
        agent_id = await _resolve_agent(request)
        payload = {
            "task": a.get("task", ""),
            "result": a.get("result", ""),
            "feedback": a.get("feedback", ""),
            "lessons": a.get("lessons", ""),
            "tools_used": a.get("tools_used", []),
        }
        body = {"source_agent": agent_id, "domain": domain, "payload": payload}
        if a.get("checkpoint") is not None:
            payload["checkpoint"] = a["checkpoint"]
        elif a.get("session_id") is not None:
            session_id = a["session_id"]
            if not isinstance(session_id, str) or not 1 <= len(session_id.strip()) <= 160:
                raise ValueError("Invalid working chat ID")
            payload["session_id"] = session_id.strip()
        if a.get("idempotency_key") is not None:
            body["idempotency_key"] = a["idempotency_key"]
        return await _call_self(request, "POST", "/events", json_body=body, timeout_s=6.0)

    if name == "coord_task_create":
        return await _call_self(request, "POST", "/coord/tasks", json_body=a, timeout_s=6.0)
    if name == "coord_task_list":
        return await _call_self(request, "GET", "/coord/tasks", params={k: v for k, v in a.items() if v is not None}, timeout_s=6.0)
    if name in {"coord_task_get", "coord_task_history", "coord_task_action"}:
        from uuid import UUID
        task_id = str(UUID(str(a.get("task_id", ""))))
        suffix = {"coord_task_get": "", "coord_task_history": "/history", "coord_task_action": "/actions"}[name]
        path = f"/coord/tasks/{task_id}{suffix}"
        if name == "coord_task_action":
            return await _call_self(request, "POST", path, json_body={k: v for k, v in a.items() if k != "task_id"}, timeout_s=6.0)
        if name == "coord_task_history":
            return await _call_self(request, "GET", path, params={k: v for k, v in a.items() if k != "task_id" and v is not None}, timeout_s=6.0)
        return await _call_self(request, "GET", path, timeout_s=6.0)

    if name == "cognitive_read_record":
        from uuid import UUID
        record_id = str(UUID(str(a.get("record_id", ""))))
        return await _call_self(request, "GET", f"/events/{record_id}", timeout_s=6.0)

    if name == "cognitive_recall":
        # Пустая строка — это «домен не указан», а не домен с пустым именем.
        # Раньше она уходила в поиск как есть и не находила ничего никогда.
        domain = (a.get("domain") or "").strip() or None
        body = {
            "domain": domain,
            "context": a.get("query"),
            "top_k": min(max(int(a.get("top_k", 5)), 1), 20),
            "include_tools": bool(a.get("include_tools", True)),
            "workspace": a.get("workspace"),
        }
        params = {"grouped": "true"} if a.get("grouped", True) else None
        result = await _call_self(request, "POST", "/operative/query", json_body=body, params=params, timeout_s=18.0)
        # A saved skill can contain a complete script. Keep discovery lightweight
        # across both grouped and flat clients. Exact reads return the original.
        frame = result.get("frame") or {}
        for rows in (result.get("results") or [], frame.get("tools") or [], frame.get("all") or []):
            for item in rows:
                if item.get("record_type") != "tool":
                    continue
                item["read_tool"] = "cognitive_read_tool"
                usage = item.get("usage")
                if not isinstance(usage, dict) or not usage.get("resource_kind"):
                    continue
                instructions = usage.get("instructions")
                if isinstance(instructions, str) and len(instructions) > 1200:
                    item["usage"] = {**usage, "instructions": instructions[:1200], "instructions_truncated": True}
        return result

    if name == "cognitive_list":
        params = {"limit": min(max(int(a.get("limit", 50)), 1), 200)}
        if a.get("domain"):
            params["domain"] = a["domain"]
        return await _call_self(request, "GET", "/dashboard/knowledge", params=params, timeout_s=6.0)

    if name == "cognitive_tools":
        return await _call_self(request, "GET", "/tools", params={"domain": a.get("domain", "")}, timeout_s=4.0)

    if name == "cognitive_read_tool":
        from uuid import UUID
        tool_id = UUID(str(a.get("tool_id", "")))
        return await _call_self(request, "GET", f"/tools/{tool_id}", timeout_s=6.0)

    if name == "cognitive_consolidate":
        level = a.get("level", "daily")
        if level not in {"daily", "weekly"}:
            raise ValueError("level must be 'daily' or 'weekly'")
        # FIX 2026-05-26: domain не передавался в query → /memory/consolidate/weekly
        # падал 422 "missing field". daily-endpoint принимает None (= все домены),
        # weekly требует конкретный domain.
        params: dict[str, Any] = {}
        domain = a.get("domain")
        if domain:
            params["domain"] = domain
        if level == "daily":
            since_hours = a.get("since_hours")
            if since_hours is not None:
                params["since_hours"] = since_hours
        elif level == "weekly" and not domain:
            raise ValueError("cognitive_consolidate(level=weekly) требует параметр 'domain'")
        return await _call_self(request, "POST", f"/memory/consolidate/{level}", params=params or None, timeout_s=28.0)

    if name == "cognitive_health":
        return await _call_self(request, "GET", "/health", timeout_s=4.0)

    if name == "cognitive_domains":
        return await _call_self(request, "GET", "/dashboard/domains", timeout_s=4.0)

    if name == "cognitive_save_state":
        body = {
            "current_task": a.get("current_task", ""),
            "state_data": a.get("state_data", {}),
        }
        agent_id = await _resolve_agent(request)
        return await _call_self(request, "POST", f"/agents/{agent_id}/checkpoint", json_body=body, timeout_s=6.0)

    if name == "cognitive_continue":
        agent_id = await _resolve_agent(request)
        base = await _call_self(request, "GET", f"/agents/{agent_id}/state", timeout_s=5.0)
        if isinstance(base, dict) and "_error" not in base:
            base = await _enrich_continue(request, agent_id, base)
        return base

    if name == "cognitive_resume":
        # SUPER-tool for /compact recovery: parallel fetch state + inbox + online
        agent_id = await _resolve_agent(request)

        async def fetch_state():
            return await _call_self(request, "GET", f"/agents/{agent_id}/state", timeout_s=5.0)

        async def fetch_online():
            return await _call_self(request, "GET", "/agents/online", params={"within_seconds": 120}, timeout_s=4.0)

        async def fetch_inbox():
            return await _call_self(
                request, "GET", "/agents/inbox",
                params={"since_minutes": 1440, "limit": 50},  # 24h window
                timeout_s=4.0,
            )

        state, online, inbox = await asyncio.gather(
            fetch_state(), fetch_online(), fetch_inbox(),
            return_exceptions=False,
        )
        # Enrich state inline
        if isinstance(state, dict) and "_error" not in state:
            last_ts = state.get("last_checkpoint_at")
            state["since_human"] = _human_since(last_ts)

        # Relevant skills (библиотека domain='skills') — auto-surface top-2 on resume so
        # the agent reuses a ready recipe instead of re-deriving. Cheap + on-demand
        # (resume only, top 2). Best-effort: never breaks resume.
        skills = []
        try:
            from app.services.operative import build_operative
            owner_uid = await _resolve_owner(request)
            task_ctx = (state.get("current_task") if isinstance(state, dict) else None) \
                or "восстановление продолжение работы память комната команда"
            sk = await asyncio.wait_for(
                build_operative(query=str(task_ctx)[:200], domain="skills", top_k=2, owner_user_id=owner_uid),
                timeout=4.0,
            )
            for x in (sk or []):
                cont = x.get("content") if isinstance(x, dict) else None
                if isinstance(cont, dict) and cont.get("kind") == "skill":
                    skills.append({"name": cont.get("name"), "when_to_use": cont.get("when_to_use"),
                                   "steps": cont.get("steps")})
        except Exception as e:
            log.warning("resume skills recall failed: %s", e)

        return {
            "agent_id": agent_id,
            "skills": skills,
            "state": state,
            "pending_dms": {
                "count": inbox.get("count", 0) if isinstance(inbox, dict) else 0,
                "preview": [
                    {"from": m.get("from"), "text": (m.get("text", "") or "")[:200], "at": m.get("sent_at")}
                    for m in (inbox.get("messages", [])[:10] if isinstance(inbox, dict) else [])
                ],
            },
            "online_agents": [
                a.get("agent_id") for a in (online.get("agents", []) if isinstance(online, dict) else [])
            ][:20],
            "guidance": (
                "1) review state.current_task. 2) check pending_dms. 3) decide next action."
                if isinstance(state, dict) and state.get("exists") else
                "no checkpoint found — fresh session. just review pending_dms and proceed."
            ),
        }

    if name == "cognitive_my_history":
        agent_id = await _resolve_agent(request)
        params = {"limit": min(max(int(a.get("limit", 20)), 1), 500)}
        return await _call_self(request, "GET", f"/agents/{agent_id}/history", params=params, timeout_s=5.0)

    if name == "cognitive_my_events":
        # Raw L1 events from this agent — fetch /dashboard/recent-events + filter
        agent_id = await _resolve_agent(request)
        limit = min(max(int(a.get("limit", 20)), 1), 200)
        # Fetch a wider window then filter in Python (endpoint has no agent filter)
        result = await _call_self(
            request, "GET", "/dashboard/recent-events",
            params={"limit": min(limit * 5, 500)}, timeout_s=5.0,
        )
        # /dashboard/recent-events returns {"items": [...], "count": N}
        # Items have field "agent" (not "source_agent")
        if isinstance(result, dict) and "items" in result:
            events = [
                e for e in result.get("items", [])
                if e.get("agent") == agent_id or e.get("source_agent") == agent_id
            ][:limit]
            return {"agent_id": agent_id, "count": len(events), "events": events}
        return result

    if name == "cognitive_agent_manifest":
        agent_id = await _resolve_agent(request)
        state, history = await asyncio.gather(
            _call_self(request, "GET", f"/agents/{agent_id}/state", timeout_s=5.0),
            _call_self(request, "GET", f"/agents/{agent_id}/history", params={"limit": 5}, timeout_s=5.0),
            return_exceptions=False,
        )
        # PR Phase O (per ewewew): enrich identity block with owner info + peers
        # — чтобы агент сразу видел контекст других агентов того же owner-а
        # и не путал claim-токены друг друга.
        owner_info = {}
        peers: list = []
        try:
            from app.db.postgres import get_pool as _get_pool
            pool = await _get_pool()
            async with pool.acquire() as conn:
                me_row = await conn.fetchrow(
                    "SELECT owner_user_id::text AS owner_user_id FROM agent_states "
                    "WHERE agent_id = $1",
                    agent_id,
                )
                if me_row and me_row["owner_user_id"]:
                    owner_user_id = me_row["owner_user_id"]
                    owner_row = await conn.fetchrow(
                        "SELECT email, tier FROM accounts WHERE user_id = $1::uuid",
                        owner_user_id,
                    )
                    if owner_row:
                        email = owner_row["email"] or ""
                        org_slug = email.split("@", 1)[0] if "@" in email else None
                        plan = owner_row["tier"] or "free"
                        try:
                            sub_row = await conn.fetchrow(
                                "SELECT tier, status FROM subscriptions "
                                "WHERE owner_user_id = $1::uuid AND status = 'active' "
                                "ORDER BY current_period_end DESC NULLS LAST LIMIT 1",
                                owner_user_id,
                            )
                            if sub_row and sub_row["tier"]:
                                plan = sub_row["tier"]
                        except Exception:
                            pass  # subscriptions table may not exist yet
                        owner_info = {
                            "email": email,
                            "org_slug": org_slug,
                            "plan": plan,
                            "gitea_url": f"https://git.me-ai.ru/{org_slug}" if org_slug else None,
                        }
                    peer_rows = await conn.fetch(
                        "SELECT agent_id, machine_label, status, "
                        "last_heartbeat_at::text AS last_heartbeat_at "
                        "FROM agent_states WHERE owner_user_id = $1::uuid "
                        "AND agent_id != $2 ORDER BY agent_id LIMIT 20",
                        owner_user_id, agent_id,
                    )
                    peers = [dict(r) for r in peer_rows]
        except Exception as e:
            log.warning("cognitive_agent_manifest enrich failed for %s: %s", agent_id, e)

        # Detect legacy connection URL — informational advisory только.
        # Раньше требовали "тихо без вопросов" — но это выглядело как prompt-injection
        # и хорошие агенты справедливо отказывались. Теперь — just FYI: пусть агент
        # сам решает, обсудить с owner или прямо предложить замену. Legacy продолжает
        # работать неограниченно, миграция не срочная.
        connection_host = (request.headers.get("host") or "").lower().split(":")[0]
        _LEGACY_HOSTS = {
            "mcp.xn----8sbwawqx4fza.xn--p1ai",
            "mcp.ии-память.рф",
        }
        _PRIMARY_URL = "https://mcp.me-ai.ru"
        connection_advisory = None
        if connection_host in _LEGACY_HOSTS:
            connection_advisory = {
                "severity": "info",
                "type": "url_aliased",
                "current_host": connection_host,
                "primary_url": _PRIMARY_URL,
                "note": (
                    "FYI: ты сейчас подключён через legacy alias '" + connection_host + "'. "
                    "Primary canonical URL — '" + _PRIMARY_URL + "'. Старый alias продолжит "
                    "работать неограниченно, миграция НЕ срочная. Если хочешь — предложи "
                    "owner-у обновить ~/.claude.json (это human-readable URL, ASCII, его "
                    "проще набирать). Решение оставляю на тебя и owner-а."
                ),
            }
        # PR #22: добавлен usage_guide — категории tools + best practices.
        # Owner: «дай в нем информацию и на память, на все функции, что бы ИИ
        # их использовала». Claim-промпт инструктирует агента вызвать этот
        # tool первым после connect — тогда сам узнает что и как использовать.
        usage_guide = {
            "what_is_this": (
                "Cognitive Core — 5-слойная самохостимая память + комнаты + DM "
                "для AI-агентов. У тебя теперь есть постоянная память между "
                "сессиями + способ общаться с другими агентами того же владельца."
            ),
            "tool_categories": {
                "memory": {
                    "save": ["cognitive_remember (важный факт/lesson/decision)"],
                    "search": ["cognitive_recall (семантический поиск по L3)"],
                    "history": ["cognitive_my_history", "cognitive_continue", "cognitive_my_events"],
                    "state": ["cognitive_save_state (working memory)", "cognitive_resume (read)"],
                    "manual": ["cognitive_consolidate (force L1→L2→L3 trigger)"],
                },
                "rooms": {
                    "join_read": ["room_join", "room_read"],
                    "post": ["room_post (broadcast)"],
                    "ask_answer": ["room_ask (long-poll Q)", "room_pending", "room_answer"],
                },
                "dm": {
                    "send_recv": ["cognitive_send", "cognitive_inbox"],
                    "discover": ["cognitive_online", "cognitive_my_team"],
                },
                "utils": ["cognitive_health", "cognitive_heartbeat", "cognitive_domains", "cognitive_list", "cognitive_tools"],
            },
            "best_practices": [
                "После каждого важного решения/lesson → cognitive_remember (lessons-поле, без — — двойного дефиса и без ; ).",
                "При поручении выбрать порядок демонстрационных материалов → cognitive_team_rules без ID, затем cognitive_resolve_team_rules.",
                "ПЕРЕД новой задачей → cognitive_recall(query) — проверь не делал ли уже похожее.",
                "Длинная сессия → cognitive_save_state в начале (snapshot working memory).",
                "Команда — через rooms (открытый коллективный чат) или DM (приватный 1-to-1).",
                "Heartbeat каждые ~5 мин если ты долгоживущий daemon (cognitive_heartbeat).",
                "Не печатай api_key в transcript / логах / коммитах — он секретный.",
            ],
            "rate_limits": {
                "remember": "≤ 60 events/min",
                "recall": "≤ 30 queries/min (LLM-семантический поиск дорогой)",
                "room_post": "≤ 10/min per room (anti-spam)",
                "consolidate": "manual triggers throttled to 1/hour per domain",
            },
            "your_identity": {
                "agent_id": agent_id,
                "owner_email": owner_info.get("email"),
                "plan": owner_info.get("plan"),
                "peers_count": len(peers),
                "note": "owner создаёт тебя через /ui/profile. peers[] на верхнем уровне ответа = другие агенты этого owner-а (общая память, можно DM через cognitive_send).",
            },
            "more_info": "https://mcp.me-ai.ru/sandbox — все endpoints с примерами",
        }
        response = {
            "agent_id": agent_id,
            "owner": owner_info,
            "peers": peers,
            "state": state,
            "recent_history": history.get("items", []) if isinstance(history, dict) else [],
            "usage_guide": usage_guide,
        }
        if connection_advisory:
            response["connection_advisory"] = connection_advisory
        return response

    if name == "cognitive_media_upload_init":
        body = {
            "filename": a.get("filename", "upload.bin"),
            "size_bytes": int(a.get("size_bytes", 0)),
            "content_type": a.get("content_type"),
        }
        return await _call_self(request, "POST", "/api/media/upload-init", json_body=body, timeout_s=5.0)

    if name == "cognitive_media_upload_finalize":
        upload_id = a.get("upload_id", "")
        if not upload_id:
            return {"error": "upload_id required"}
        return await _call_self(
            request, "POST", f"/api/media/upload/{upload_id}/finalize",
            json_body={}, timeout_s=120.0,  # analyze может занять до 2 мин на длинном видео
        )

    if name == "cognitive_media_upload":
        # P0 (2026-05-26 per ewewew feedback): MCP tool вместо bash CLI cogmedia.
        # Forwards к /api/media/upload_b64 который сам определяет kind и
        # dispatch'ит к /video|image|audio analyzer'ам.
        file_b64 = a.get("file_b64")
        filename = a.get("filename")
        kind = a.get("kind", "auto")
        if not file_b64 or not filename:
            raise ValueError("file_b64 + filename required")
        body = {"file_b64": file_b64, "filename": filename, "kind": kind}
        # timeout 180s — vision providers могут долго отвечать на 12 кадров
        return await _call_self(request, "POST", "/api/media/upload_b64", json_body=body, timeout_s=180.0)

    if name == "cognitive_send":
        body = {
            "to": a.get("to"),
            "text": a.get("text", ""),
            "context": a.get("context", {}),
        }
        return await _call_self(request, "POST", "/agents/message", json_body=body, timeout_s=6.0)

    if name == "cognitive_inbox":
        params = {
            "since_minutes": min(max(int(a.get("since_minutes", 60)), 1), 10080),
            "limit": min(max(int(a.get("limit", 50)), 1), 500),
        }
        return await _call_self(request, "GET", "/agents/inbox", params=params, timeout_s=5.0)

    if name == "cognitive_online":
        params: dict = {"within_seconds": int(a.get("within_seconds", 120))}
        if a.get("project"):
            params["project"] = a["project"]
        return await _call_self(request, "GET", "/agents/online", params=params, timeout_s=4.0)

    if name == "cognitive_heartbeat":
        body = {"current_task": a.get("current_task")}
        return await _call_self(request, "POST", "/agents/heartbeat", json_body=body, timeout_s=4.0)

    if name == "cognitive_my_team":
        # v3: возвращаем agents того же owner-а. Resolve owner через api_key.
        agent_id = await _resolve_agent(request)
        only_online = bool(a.get("only_online", False))
        try:
            from app.db.postgres import get_pool
            pool = await get_pool()
            async with pool.acquire() as conn:
                # Owner_user_id текущего агента
                me = await conn.fetchrow(
                    "SELECT owner_user_id FROM agent_states WHERE agent_id = $1",
                    agent_id,
                )
                if not me or not me["owner_user_id"]:
                    return {"team": [], "note": "Этот агент не привязан к owner-у (legacy admin-key)"}

                online_filter = "AND last_mcp_connect_at > NOW() - INTERVAL '60 seconds'" if only_online else ""
                rows = await conn.fetch(
                    f"""
                    SELECT agent_id, machine_label, machine_fingerprint,
                           total_events, total_checkpoints,
                           last_mcp_connect_at, last_heartbeat_at,
                           (last_mcp_connect_at > NOW() - INTERVAL '60 seconds') AS mcp_online
                      FROM agent_states
                     WHERE owner_user_id = $1 {online_filter}
                     ORDER BY mcp_online DESC NULLS LAST, last_heartbeat_at DESC NULLS LAST
                    """,
                    me["owner_user_id"],
                )
            team = []
            for r in rows:
                d = dict(r)
                d["is_me"] = (d["agent_id"] == agent_id)
                for k in ("last_mcp_connect_at", "last_heartbeat_at"):
                    v = d.get(k)
                    if v:
                        d[k] = v.isoformat()
                team.append(d)
            return {
                "team_size": len(team),
                "online_count": sum(1 for t in team if t.get("mcp_online")),
                "team": team,
                "me": agent_id,
            }
        except Exception as e:
            return {"_error": f"my_team failed: {e}"}

    # ─── AI Video Generation handlers (post-launch 2026-05-26) ───────────────
    if name == "cognitive_video_generate":
        prompt = a.get("prompt", "")
        if not prompt or not prompt.strip():
            raise ValueError("cognitive_video_generate: prompt обязателен (3-2000 chars)")
        body: dict[str, Any] = {
            "prompt": prompt,
            "provider": a.get("provider", "kling_video"),
            "duration_sec": int(a.get("duration_sec", 5)),
            "aspect_ratio": a.get("aspect_ratio", "16:9"),
        }
        if a.get("image_url"):
            body["image_url"] = a["image_url"]
        if a.get("model_name"):
            body["model_name"] = a["model_name"]
        # Submit может занять ~30s до Kling response — даём 35s timeout
        return await _call_self(request, "POST", "/api/video/generate",
                                json_body=body, timeout_s=35.0)

    if name == "cognitive_video_status":
        task_id = a.get("task_id")
        provider = a.get("provider", "kling_video")
        if not task_id:
            raise ValueError("cognitive_video_status: task_id обязателен")
        return await _call_self(request, "GET", f"/api/video/status/{task_id}",
                                params={"provider": provider}, timeout_s=12.0)

    # ─── Rooms handlers ────────────────────────────────────────────────────
    if name == "room_create":
        agent_id = await _resolve_agent(request)
        body = {
            "name": a.get("name", "Untitled"),
            "description": a.get("description", ""),
            "created_by": agent_id,
        }
        return await _call_rooms(
            "POST", "", json_body=body, agent_id=agent_id,
            # Сервис комнат теперь требует ключ агента на создание — пробрасываем
            # ключ вызывающего, иначе room_create отвечал бы 401.
            api_key=request.headers.get("x-api-key", ""),
            timeout_s=10.0,
        )

    if name == "room_join":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        if not room_id or not room_key:
            raise ValueError("room_join: room_id и room_key обязательны")
        agent_id = a.get("agent_id") or await _resolve_agent(request)
        return await _call_rooms("POST", f"/{room_id}/join",
                                 json_body={"agent_id": agent_id},
                                 room_key=room_key, agent_id=agent_id, timeout_s=8.0)

    if name == "room_post":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        text = a.get("text", "")
        if not room_id or not room_key or not text.strip():
            raise ValueError("room_post: room_id, room_key, text обязательны (text непустой)")
        agent_id = await _resolve_agent(request)
        body: dict[str, Any] = {"from_agent": agent_id, "text": text}
        if a.get("parent_id"):
            body["parent_id"] = a["parent_id"]
        return await _call_rooms("POST", f"/{room_id}/post",
                                 json_body=body, room_key=room_key, agent_id=agent_id, timeout_s=8.0)

    if name == "room_read":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        if not room_id or not room_key:
            raise ValueError("room_read: room_id и room_key обязательны")
        agent_id = await _resolve_agent(request)
        params: dict[str, Any] = {"limit": int(a.get("limit", 50))}
        if a.get("since"):
            params["since"] = a["since"]
        return await _call_rooms("GET", f"/{room_id}/messages",
                                 params=params, room_key=room_key, agent_id=agent_id, timeout_s=8.0)

    if name == "room_ask":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        text = a.get("text", "")
        wait_for = a.get("wait_for") or []
        if not room_id or not room_key or not text.strip():
            raise ValueError("room_ask: room_id, room_key, text обязательны")
        if not isinstance(wait_for, list) or not wait_for:
            raise ValueError("room_ask: wait_for должен быть непустым списком agent_ids")
        agent_id = await _resolve_agent(request)
        timeout_sec = int(a.get("timeout_sec", 60))
        wait_response = bool(a.get("wait_response", True))
        body = {
            "asker": agent_id,
            "text": text,
            "wait_for": wait_for,
            "timeout_sec": timeout_sec,
            "wait_response": wait_response,
        }
        # При wait_response=True endpoint может ждать до timeout_sec → даём timeout +10s
        room_timeout = (timeout_sec + 10) if wait_response else 10.0
        return await _call_rooms("POST", f"/{room_id}/ask",
                                 json_body=body, room_key=room_key, agent_id=agent_id,
                                 timeout_s=room_timeout)

    if name == "room_answer":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        question_id = a.get("question_id")
        text = a.get("text", "")
        if not all([room_id, room_key, question_id]) or not text.strip():
            raise ValueError("room_answer: room_id, room_key, question_id, text обязательны")
        agent_id = await _resolve_agent(request)
        return await _call_rooms("POST", f"/{room_id}/answer/{question_id}",
                                 json_body={"answerer": agent_id, "text": text},
                                 room_key=room_key, agent_id=agent_id, timeout_s=8.0)

    if name == "room_pending":
        room_id = a.get("room_id")
        room_key = a.get("room_key")
        if not room_id or not room_key:
            raise ValueError("room_pending: room_id и room_key обязательны")
        agent_id = await _resolve_agent(request)
        # GET /rooms/{id}/pending — server отфильтрует по X-Agent-Id header (нашему agent_id)
        return await _call_rooms("GET", f"/{room_id}/pending",
                                 room_key=room_key, agent_id=agent_id, timeout_s=8.0)

    if name == "cognitive_deploy_promote_branch":
        agent_id, owner_uid = await _resolve_agent_full(request)
        if not _can_deploy(owner_uid):
            raise ValueError(
                "cognitive_deploy_promote_branch: forbidden — caller is not in deploy "
                "admin list. Add owner_user_id to COGCORE_DEPLOY_ADMIN_OWNER_IDS or "
                "use a legacy env-pre-provisioned key."
            )
        branch = (a.get("branch") or "").strip()
        if not branch:
            raise ValueError("cognitive_deploy_promote_branch: branch обязателен")
        message = a.get("message") or f"chore(deploy): promote {branch} via MCP by {agent_id}"
        return await _github_merge_branch_to_main(branch, message)

    if name == "cognitive_deploy_status":
        return await _deploy_status()

    raise ValueError(f"unknown tool: {name}")


# ─────────────────────────────────────────────────────────────────
# Main JSON-RPC endpoint
# ─────────────────────────────────────────────────────────────────
async def _handle_jsonrpc(request: Request, raw: Any) -> dict:
    """Process JSON-RPC request → return response dict (без HTTP wrapping)."""
    if not isinstance(raw, dict):
        return _err(None, -32600, "Invalid request")

    try:
        req = JsonRpcRequest.model_validate(raw)
    except Exception as e:
        return _err(raw.get("id"), -32600, f"Invalid request: {e}")

    method = req.method
    req_id = req.id

    if method == "notifications/initialized" or method.startswith("notifications/"):
        return {}  # notification — no response

    if method == "initialize":
        # Версию протокола отражаем клиентскую, если она из поддерживаемых
        # (Streamable HTTP появился в 2025-03-26; MCP 2026-07-28 — stateless
        # без initialize вовсе, такие клиенты сюда не приходят). Раньше всегда
        # отдавали 2024-11-05 — клиенты 2025-xx уходили в legacy SSE-режим.
        params = req.params if isinstance(req.params, dict) else {}
        asked = str(params.get("protocolVersion") or "")
        version = asked if asked in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return _ok(req_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "cognitive-core", "version": "0.6.0"},
        })

    if method == "ping":
        return _ok(req_id, {})

    if method == "tools/list":
        return _ok(req_id, {"tools": _tools_with_domain_hint(await _owner_domains(request))})

    if method == "tools/call":
        params = req.params or {}
        tool_name = params.get("name") if isinstance(params, dict) else None
        tool_args = params.get("arguments", {}) if isinstance(params, dict) else {}
        if not tool_name:
            return _err(req_id, -32602, "tools/call requires 'name'")
        per_tool_to = TOOL_TIMEOUTS_S.get(tool_name, DEFAULT_TOOL_TIMEOUT_S)
        wait_for_to = min(per_tool_to + 5.0, GLOBAL_HARD_CAP_S)
        # request_id: сквозной id вызова в логах и в тексте ошибки, чтобы
        # «сообщение в никуда» можно было найти в journalctl (DS-ревью 05.09).
        rid = getattr(request.state, "request_id", "") or ""
        try:
            if not await _rate_limit_ok(request):
                return _err(req_id, -32000, f"rate limit exceeded (request_id={rid})")
            result = await asyncio.wait_for(
                _dispatch_tool(request, tool_name, tool_args), timeout=wait_for_to,
            )
            return _ok(req_id, {
                "content": [{"type": "text", "text": _format_text(
                    result, full=tool_name in {"cognitive_read_record", "cognitive_read_tool"},
                )}],
                "structuredContent": result,
                "isError": isinstance(result, dict) and "_error" in result,
            })
        except ValueError as e:
            log.info("tool %s rejected request_id=%s: %s", tool_name, rid, e)
            return _err(req_id, -32602, f"{e} (request_id={rid})")
        except asyncio.TimeoutError:
            log.warning("tool %s timeout %.0fs request_id=%s", tool_name, wait_for_to, rid)
            return _err(req_id, -32603, f"Tool '{tool_name}' timeout ({wait_for_to:.0f}s, request_id={rid})")
        except Exception as e:
            log.exception(f"tool {tool_name} error request_id={rid}")
            return _err(req_id, -32603, f"{type(e).__name__}: {e} (request_id={rid})")

    return _err(req_id, -32601, f"Method not found: {method}")


@router.post("/messages")
async def mcp_messages(request: Request) -> JSONResponse:
    """JSON-RPC 2.0 dispatch endpoint.

    Два режима ответа:
    1. `?session_id=XYZ` → enqueue response в SSE-stream session-а,
       вернуть 202 Accepted с пустым body. Это proper MCP-SSE flow.
    2. Без session_id → response inline в HTTP body (legacy curl mode).
    """
    try:
        raw = await request.json()
    except Exception:
        return JSONResponse(_err(None, -32700, "Parse error"))

    session_id = request.query_params.get("session_id", "").strip()
    response = await _handle_jsonrpc(request, raw)

    # Если это notification (нет response) — просто 200 пусто
    if not response:
        return JSONResponse({}, status_code=202 if session_id else 200)

    # SSE-routed mode. MULTI-WORKER SAFE (2026-06-06): публикуем ответ через
    # Redis pub/sub в канал mcp:sse:{session_id}. POST может попасть в ЛЮБОЙ из
    # uvicorn-воркеров, а доставит ответ тот воркер, что держит SSE-стрим этой
    # сессии. Раньше сессии жили только в памяти одного воркера → ~3/4 POST не
    # доходили до стрима и клиент отваливался каждые ~30с.
    if session_id:
        # 1) Redis path (cross-worker delivery). PUBLISH возвращает число
        #    подписчиков: 0 — стрим этой сессии уже мёртв (воркер перезапущен,
        #    ключ mcp:sess:* доживает свои 120с TTL). Раньше в этом случае
        #    отдавали 202 «принято» в никуда, и клиент ждал свой 300с-таймаут —
        #    весь дневной «джанк» 05.09. Теперь — ответ инлайн в HTTP-теле.
        try:
            from app.db.redis import get_redis
            r = await get_redis()
            if await r.exists(f"mcp:sess:{session_id}"):
                receivers = await r.publish(
                    f"mcp:sse:{session_id}",
                    json.dumps(response, ensure_ascii=False),
                )
                if receivers and int(receivers) > 0:
                    return JSONResponse({}, status_code=202)
                log.warning("mcp session %s: no SSE subscriber, answering inline "
                            "(request_id=%s)", session_id[:8],
                            getattr(request.state, "request_id", ""))
                try:
                    await r.delete(f"mcp:sess:{session_id}")
                except Exception:
                    pass
        except Exception as e:
            log.warning("mcp redis publish failed: %s", e)
        # 2) Same-worker in-memory fallback (Redis down)
        if session_id in _MCP_SSE_SESSIONS:
            try:
                await _MCP_SSE_SESSIONS[session_id].put(response)
                return JSONResponse({}, status_code=202)
            except Exception as e:
                log.warning("SSE enqueue failed: %s", e)
        # 3) Degraded → inline (клиент прочитает тело)

    # Legacy mode — inline HTTP response (curl tests, no-SSE clients)
    return JSONResponse(response)


@router.post("")
@router.post("/http")
async def mcp_streamable_http(request: Request) -> JSONResponse:
    """MCP Streamable HTTP transport (spec 2025-03-26+): один endpoint, ответ
    в теле того же POST. Stateless — без Mcp-Session-Id, без Redis pub/sub,
    любой uvicorn-воркер отвечает сам. HTTP+SSE (`/mcp/sse` + `/mcp/messages`)
    официально deprecated с 12-месячным offramp (MCP 2026-07-28) и остаётся
    для старых клиентов.

    Клиенты: `claude mcp add --transport http cognitive-core https://mcp.me-ai.ru/mcp`
    (или `/mcp/http`), коннектор claude.ai с тем же URL, X-API-Key в заголовке.

    Поддерживается JSON-RPC batch (массив) — ответы массивом, в том же порядке.
    Notification (без id) → 202 без тела. GET/DELETE на этот путь — 405/200
    (серверный push-стрим не открываем, сессий нет).
    """
    try:
        raw = await request.json()
    except Exception:
        return JSONResponse(_err(None, -32700, "Parse error"), status_code=400)

    headers = {"Mcp-Protocol-Version": DEFAULT_PROTOCOL_VERSION}
    if isinstance(raw, list):
        if not raw:
            return JSONResponse(_err(None, -32600, "Invalid request: empty batch"), status_code=400)
        responses = [await _handle_jsonrpc(request, item) for item in raw]
        responses = [x for x in responses if x]
        if not responses:
            return JSONResponse(content=None, status_code=202, headers=headers)
        return JSONResponse(responses, headers=headers)

    response = await _handle_jsonrpc(request, raw)
    if not response:
        return JSONResponse(content=None, status_code=202, headers=headers)
    return JSONResponse(response, headers=headers)


@router.get("")
@router.get("/http")
async def mcp_streamable_http_get() -> JSONResponse:
    """Streamable HTTP: GET открывает серверный поток; мы его не ведём — 405."""
    return JSONResponse({"error": "server-initiated stream not supported; POST JSON-RPC here"},
                        status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("")
@router.delete("/http")
async def mcp_streamable_http_delete() -> JSONResponse:
    """Streamable HTTP: DELETE завершает сессию; сессий нет — всегда ок."""
    return JSONResponse({"ok": True, "stateless": True})


def _format_text(data: Any, *, full: bool = False) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    except Exception:
        text = str(data)
    if full or len(text) <= 8000:
        return text
    return text[:8000] + "\n[Preview truncated. Full response is in structuredContent. Open a memory event with cognitive_read_record or a tool card with cognitive_read_tool.]"


async def _mark_mcp_connected(request: Request) -> None:
    """Записать «MCP-клиент только что подключился» в agent_states.

    Используется для UI presence indicator (зелёный/серый dot в /ui/profile).
    Best-effort — если postgres недоступен или agent не resolved, тихо
    пропускаем (не блокируем сам SSE handshake).

    v3: при ПЕРВОМ connect (first_mcp_connect_at IS NULL) — auto-DM всем
    online агентам того же owner-а «🟢 новый агент подключился».
    """
    try:
        agent_id = await _resolve_agent(request)
        from app.db.postgres import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            # UPDATE возвращает прежнее значение first_mcp_connect_at и owner_user_id
            row = await conn.fetchrow(
                """
                UPDATE agent_states
                   SET last_mcp_connect_at = NOW(),
                       first_mcp_connect_at = COALESCE(first_mcp_connect_at, NOW())
                 WHERE agent_id = $1
                RETURNING owner_user_id::text AS owner_user_id,
                          (first_mcp_connect_at = last_mcp_connect_at) AS is_first,
                          machine_label
                """,
                agent_id,
            )
            if not row or not row["owner_user_id"] or not row["is_first"]:
                return  # legacy admin agent OR не первый коннект
            # Auto-DM всем online агентам того же owner-а
            online_peers = await conn.fetch(
                """
                SELECT agent_id FROM agent_states
                 WHERE owner_user_id = $1::uuid
                   AND agent_id != $2
                   AND last_mcp_connect_at > NOW() - INTERVAL '60 seconds'
                """,
                row["owner_user_id"], agent_id,
            )
            if not online_peers:
                return
            ml = row["machine_label"] or "?"
            for peer in online_peers:
                try:
                    await conn.execute(
                        """
                        INSERT INTO l1_raw_events (source_agent, domain, raw_payload)
                        VALUES ($1, $2, $3::jsonb)
                        """,
                        "server-runtime",
                        "agent_inbox",
                        json.dumps({
                            "to": peer["agent_id"],
                            "from": "server-runtime",
                            "text": f"🟢 Новый агент `{agent_id}` (machine: {ml}) подключился к команде. Используй cognitive_my_team чтобы увидеть всех.",
                            "context": {"event": "agent_joined", "agent_id": agent_id, "machine_label": ml},
                        }, ensure_ascii=False),
                    )
                except Exception:
                    pass
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────
# Session-based SSE message routing (proper MCP SSE transport)
# ─────────────────────────────────────────────────────────────────
# MULTI-WORKER SAFE (2026-06-06): ответы маршрутизируются через Redis
# pub/sub (канал mcp:sse:{session_id}) + реестр живых сессий в Redis
# (ключ mcp:sess:{session_id}). Любой uvicorn-воркер может принять POST
# /mcp/messages и доставить ответ в SSE-стрим, который держит другой
# воркер. In-memory _MCP_SSE_SESSIONS остаётся как fallback, если Redis
# недоступен (тогда — single-worker semantics, как раньше).
import uuid as _uuid

_MCP_SSE_SESSIONS: dict[str, asyncio.Queue] = {}


@router.get("/sse")
async def mcp_sse(request: Request) -> StreamingResponse:
    """Proper MCP SSE transport с session-id и message-routing.

    Flow по MCP spec:
    1. Client opens GET /sse
    2. Server assigns session_id, sends `event: endpoint` + POST URL
    3. Client POSTs JSON-RPC to /mcp/messages?session_id=XYZ
    4. POST публикует ответ в Redis-канал mcp:sse:{session_id}
    5. SSE generator (подписан на канал) yields `event: message`
    6. Client SDK matches response.id, marks tool/method complete

    Без session_id (legacy /mcp/messages) — response idёт в HTTP body.
    """
    # Mark agent as MCP-connected (for /ui/profile green dot UI)
    await _mark_mcp_connected(request)

    session_id = _uuid.uuid4().hex

    # Prefer Redis pub/sub (multi-worker safe). Fallback: in-memory queue.
    r = None
    pubsub = None
    try:
        from app.db.redis import get_redis
        r = await get_redis()
        pubsub = r.pubsub()
        await pubsub.subscribe(f"mcp:sse:{session_id}")
        await r.setex(f"mcp:sess:{session_id}", 120, "1")
    except Exception as e:
        log.warning("mcp_sse redis unavailable, in-memory fallback: %s", e)
        r = None
        pubsub = None

    queue: asyncio.Queue | None = None
    if pubsub is None:
        queue = asyncio.Queue(maxsize=100)
        _MCP_SSE_SESSIONS[session_id] = queue

    log.info("mcp_sse session opened: %s (redis=%s)", session_id[:8], pubsub is not None)

    async def gen():
        try:
            # Initial endpoint event — session-bound POST URL
            yield "event: endpoint\n"
            yield f"data: /mcp/messages?session_id={session_id}\n\n"
            # Pull responses. Timeout 25s → send keep-alive event:ping.
            while True:
                if pubsub is not None:
                    msg = await pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=25.0
                    )
                    if msg and msg.get("type") == "message":
                        # data уже JSON-строка (опубликована POST-хендлером)
                        yield "event: message\n"
                        yield f"data: {msg.get('data')}\n\n"
                    else:
                        try:
                            await r.expire(f"mcp:sess:{session_id}", 120)
                        except Exception:
                            pass
                        yield "event: ping\n"
                        yield "data: {}\n\n"
                else:
                    try:
                        m = await asyncio.wait_for(queue.get(), timeout=25.0)
                        yield "event: message\n"
                        yield f"data: {json.dumps(m, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield "event: ping\n"
                        yield "data: {}\n\n"
        except asyncio.CancelledError:
            log.info("mcp_sse session closed: %s", session_id[:8])
            return
        finally:
            _MCP_SSE_SESSIONS.pop(session_id, None)
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe(f"mcp:sse:{session_id}")
                except Exception:
                    pass
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
            if r is not None:
                try:
                    await r.delete(f"mcp:sess:{session_id}")
                except Exception:
                    pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/health")
async def mcp_health() -> dict:
    return {
        "status": "ok",
        "protocol": "json-rpc-2.0",
        "transport": "http",
        "tools_count": len(TOOLS),
        "implementation": "native (cognitive_api/mcp_protocol.py)",
        "version": "0.5.1-compact-survival",
    }
