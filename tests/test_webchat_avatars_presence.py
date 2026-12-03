"""Аватары у сообщений и «кто в сети» в полосе адресатов (03.12.2026).

Владелец: «аватары добавь» (слева от сообщений агентов было пустое поле)
и «покажи кто в сети обращения» (у чипов «Кому» отмечены были только
те, кто на связи; остальные выглядели так же, как живые).
Проверяем по исходнику страницы и одним прогоном renderRecipients в node.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
WEBCHAT = (ROOT / "sandbox" / "webchat.html").read_text(encoding="utf-8")


def test_аватар_у_сообщения_агента():
    assert ".mava{" in WEBCHAT and ".mava.ghost{visibility:hidden}" in WEBCHAT
    тело = WEBCHAT[WEBCHAT.index("function render(m){"):WEBCHAT.index("// Длинный отчёт складываем")]
    assert "ава.className='mava'+(sameSender?' ghost':'')" in тело
    # имя агента только через textContent/title — не в innerHTML
    assert "ава.textContent=initials(" in тело
    assert "ава.innerHTML" not in тело
    # свои сообщения без аватара
    assert "if(!mine){" in тело


def test_подпись_сдвинута_на_ширину_аватара():
    assert "w.className='who с-аватаром'" in WEBCHAT
    assert re.search(r"\.who\.с-аватаром\{margin-left:51px\}", WEBCHAT)


def _render_recipients(parts):
    start = WEBCHAT.index("function humanSince(")
    end = WEBCHAT.index("function insertMention(")
    код = WEBCHAT[start:end]
    script = (
        "const H=s=>(s||'').replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));"
        "let rcpKey='';"
        "const bar={hidden:true,innerHTML:'',querySelectorAll:()=>[]};"
        "const document={getElementById:()=>bar};"
        + код
        + f"renderRecipients({json.dumps(parts)});process.stdout.write(bar.innerHTML);"
    )
    return subprocess.run(["node", "-e", script], capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


def test_кто_в_сети_первым_и_отмечен():
    html = _render_recipients([
        {"agent_id": "crm", "display_name": "CRM", "online": False, "last_seen": None},
        {"agent_id": "kimi-code", "display_name": "kimi-code", "online": True},
        {"agent_id": "qwen", "display_name": "qwen", "online": False, "last_seen": None},
    ])
    assert "на связи 1 из 3" in html
    # на связи — первым, с залитым кружком; остальные приглушены, пустой кружок
    assert html.index("@kimi-code") < html.index("@CRM")
    assert '<i class="pdot"></i>@kimi-code' in html
    assert 'class="rcp-chip off"' in html and '<i class="pdot off"></i>@CRM' in html
