"""Присутствие агентов в комнате (Фаза 3 «штаб»).

Владелец не видел, кто из флота реально на связи: список участников отдавался
без признака присутствия, а строка статуса всегда врала «агенты на связи».
Здесь закрепляем контракт: participant получает online + last_seen, а интерфейс
показывает точку на чипе и число «N на связи», не перебивая индикатор печати.

Без БД: пул подменяется моком (как tests/test_owner_gate.py), UI проверяется по
исходнику страницы.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api import user as user_mod

OWNER = "35cc4c15-0054-477d-ad35-a7872fff7b71"
WEBCHAT = (pathlib.Path(__file__).resolve().parents[1] / "sandbox" / "webchat.html").read_text(encoding="utf-8")
SRC = pathlib.Path(user_mod.__file__).read_text(encoding="utf-8")


def _pool(room, participants, messages, count=0):
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=room)
    conn.fetch = AsyncMock(side_effect=[participants, messages])
    conn.fetchval = AsyncMock(return_value=count)

    class _Acquire:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, *a):
            return False

    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_Acquire())
    return pool


ROOM = {
    "id": "r1", "name": "штаб", "api_key": "rk_x", "is_public": True,
    "owner_user_id": OWNER, "created_at": None,
    "conductor_agent_id": None, "room_mode": "plain",
}


def _participant(**over):
    base = {
        "agent_id": "dsdsd", "role": "member", "joined_at": None, "last_seen_at": None,
        "agent_label": "Память", "auto_respond": False, "standin_enabled": False,
        "last_seen": None, "online": False,
    }
    base.update(over)
    return base


async def _detail(participants):
    pool = _pool(ROOM, participants, [])
    with patch.object(user_mod, "require_user",
                      AsyncMock(return_value=SimpleNamespace(user_id=OWNER, email="o@e"))), \
         patch.object(user_mod, "get_pool", AsyncMock(return_value=pool)):
        return await user_mod.get_my_room_detail("r1", MagicMock())


class TestPresenceMapping:
    @pytest.mark.asyncio
    async def test_online_agent_marked_and_last_seen_iso(self):
        seen = datetime(2026, 9, 6, 12, 0, tzinfo=timezone.utc)
        d = await _detail([_participant(online=True, last_seen=seen)])
        p = d["participants"][0]
        assert p["online"] is True
        # datetime обязан уехать строкой: JSON-ответ иначе не сериализуется.
        assert p["last_seen"] == seen.isoformat()
        assert isinstance(p["last_seen"], str)

    @pytest.mark.asyncio
    async def test_offline_agent_keeps_null_last_seen(self):
        d = await _detail([_participant(online=False, last_seen=None)])
        p = d["participants"][0]
        assert p["online"] is False
        assert p["last_seen"] is None

    @pytest.mark.asyncio
    async def test_listener_room_signal_is_separate_from_agent_presence(self):
        seen = datetime(2026, 12, 3, 8, 47, tzinfo=timezone.utc)
        d = await _detail([_participant(
            agent_id="qwen", platform="orchestra-listener", last_seen_at=seen,
        )])
        p = d["participants"][0]
        assert p["platform"] == "orchestra-listener"
        assert p["last_seen_at"] == seen.isoformat()
        assert p["online"] is False
        assert p["last_seen"] is None
        assert "p.last_seen_at, p.platform" in SRC

    @pytest.mark.asyncio
    async def test_presence_does_not_disturb_existing_fields(self):
        d = await _detail([_participant(online=True, agent_label="Память")])
        p = d["participants"][0]
        assert p["display_name"] == "Память"
        assert p["agent_id"] == "dsdsd"
        assert "standin" in p or "auto_respond" in p


class TestPresenceSQL:
    def test_uses_both_liveness_marks(self):
        # Агент может быть жив по любой из двух отметок; одной недостаточно.
        assert "GREATEST(s.last_mcp_connect_at, s.last_heartbeat_at)" in SRC

    def test_window_is_300_seconds(self):
        assert "INTERVAL '300 seconds'" in SRC

    def test_default_heartbeat_is_not_presence(self):
        """last_heartbeat_at DEFAULT NOW() = created_at у агента, который ни разу
        не выходил на связь. Без этой защиты шесть участников orchestra
        показывали один и тот же «был(а): 2026-08-10T17:02:43» — время
        пересоздания комнаты. Отметка ≤ created_at → last_seen NULL, online false."""
        block = SRC[SRC.index("AS last_seen"):SRC.index("AS online")]
        assert "> s.created_at" in SRC[:SRC.index("AS last_seen")][-400:]
        assert "> s.created_at" in block

    def test_online_never_null(self):
        # Без COALESCE агент без отметок дал бы online=None, и UI показал бы
        # «неизвестно» как «онлайн».
        online = SRC.split("AS last_seen", 1)[1].split("AS online", 1)[0]
        assert "COALESCE(" in online

    def test_no_new_tables_used(self):
        i = SRC.index("AS online")
        block = SRC[i - 600:i]
        assert "room_presence" not in block and "presence_table" not in block


class TestPresenceUI:
    def test_chip_shows_dot_for_online(self):
        assert "p.online===true||p.listenerReady?'<i class=\"pdot\" aria-hidden=\"true\"></i>':''" in WEBCHAT
        assert ".rcp-chip .pdot{" in WEBCHAT

    def test_dedup_key_includes_presence(self):
        # Иначе бар не перерисуется, когда агент ожил: ключ не изменится.
        assert "[p.agent_id,p.name,roomActivityLabel(p),p.online,p.listenerReady,personNote(p.agent_id)]" in WEBCHAT

    def test_presence_includes_recent_activity_without_online_badge(self):
        assert "p.online===true || p.listenerReady || p.recent" in WEBCHAT
        assert "m.origin==='standin'" in WEBCHAT
        assert "now-ts>roomActivityWindowMs" in WEBCHAT

    def test_typing_wins_over_presence(self):
        # Статус печати остаётся в шапке независимо от списка участников.
        i = WEBCHAT.index("function applyPresence(")
        body = WEBCHAT[i:WEBCHAT.index("function updateTypingBar(", i)]
        assert "else if(!typingLabels.length)" in body
        assert body.index("else if(!typingLabels.length)") < body.index("chatStatus.textContent=''")

    def test_presence_updated_from_paint_after_typing(self):
        i_t = WEBCHAT.index("updateTypingBar(d && d.typing);")
        i_p = WEBCHAT.index("updateRoomPeople(d);")
        assert i_t < i_p, "печать должна применяться раньше присутствия"

    def test_recipients_call_kept(self):
        assert "activeRecipients=active" in WEBCHAT
        assert "renderRecipients(destination)" in WEBCHAT
        assert 'id="rcpBar"' in WEBCHAT

    def test_inline_script_parses(self, tmp_path):
        body = WEBCHAT.split("<script>", 1)[1].rsplit("</script>", 1)[0]
        f = tmp_path / "t.js"
        # new Function, а не node --check: в скрипте страницы есть return верхнего уровня.
        f.write_text("new Function(" + json.dumps(body) + ");", encoding="utf-8")
        # encoding явно: на Windows text=True декодирует stdout/stderr кодировкой
        # консоли (cp1251), и UTF-8 вывод node превращается в мусор — в stderr
        # упавшего теста вместо сообщения был бы «РЅРµ ...».
        r = subprocess.run(["node", str(f)], capture_output=True, text=True,
                           encoding="utf-8")
        assert r.returncode == 0, r.stderr
