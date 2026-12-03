"""Пузырь «печатает» в веб-чате именованный (03.12, владелец: «не вижу что пишет»)."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "sandbox" / "webchat.html").read_text(encoding="utf-8")


def _func(name: str) -> str:
    m = re.search(r"\nfunction " + name + r"\(.*?\n}\n", HTML, re.S)
    assert m, name
    return m.group(0)


def test_bubble_is_not_anonymous_dots():
    assert "typingEl.innerHTML='<div class=\"bubble\"><span class=\"dots\">" not in HTML
    assert "typing-who" in _func("typingBubbleHTML")
    assert "showTyping(t)" in HTML                      # адресат берётся из отправленного текста


def test_typing_bar_drives_bubble():
    body = _func("updateTypingBar")
    assert "showTyping('', 'typing')" in body and "renderTypingBubble()" in body


@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_bubble_text_in_node():
    код = "\n".join([
        "const H=s=>String(s);",
        "const personNames=new Map([['kimi-code','Kimi'],['codex-desktop','GPT (Codex)']]);",
        "const personColors=['#000'];const initials=n=>n.slice(0,2);",
        "let typingLabels=[], waitingFor=[], waitingSince=0, roomId='r', supportRoomId='s';",
        "const WAIT_SHOW_MS=600000, WAIT_SLOW_MS=60000;",
        _func("personName"), _func("avatar"), _func("mentionsOf"), _func("typingBubbleHTML"),
        "const out={};",
        "waitingFor=mentionsOf('проверь @kimi-code и @dsdsd.'); out.wait=typingBubbleHTML(); out.ids=waitingFor;",
        "waitingSince=Date.now()-3*60000; out.slow=typingBubbleHTML(); waitingSince=Date.now();",
        "waitingFor=[]; out.none=typingBubbleHTML();",
        "typingLabels=['codex-desktop']; out.live=typingLabels.length&&typingBubbleHTML();",
        "console.log(JSON.stringify(out));",
    ])
    r = subprocess.run(["node", "-e", код], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ids"] == ["kimi-code"]
    assert "ждём ответ: Kimi" in out["wait"] and "person-avatar" in out["wait"]
    assert "Kimi пока не ответил · 3 мин" in out["slow"]                 # «услышал или нет» — честный счёт
    assert "Отправлено, ждём ответ" in out["none"]
    assert "GPT (Codex) печатает…" in out["live"]
