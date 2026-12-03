"""Ответ / мнение / поправка / уточнение и вопрос с вариантами (владелец 03.12)."""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "sandbox" / "webchat.html").read_text(encoding="utf-8")


def _block(start: str, end: str) -> str:
    i = HTML.index(start)
    return HTML[i:HTML.index(end, i)]


def test_actions_bar_and_submit_prefix():
    for k in ("'Ответ'", "'Мнение'", "'Поправка'", "'Уточнение'"):
        assert k in HTML
    assert 'id="replyBar"' in HTML and "msg-actions" in HTML and "markCorrected(text, m.id)" in HTML
    assert "return replyPrefix(replyTo)+t" in HTML and "t=withReply(t)" in HTML
    assert "replyTo.kind!=='Мнение'" in HTML          # мнение не зовёт автора само


@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_reply_and_choices_roundtrip_in_node():
    код = "\n".join([
        "const H=s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/\"/g,'&quot;');",
        "const renderText=s=>'<p>'+H(s)+'</p>';",
        _block("const REPLY_KINDS=[", "function renderText(s){"),
        "const out={};",
        "const r={kind:'Поправка',author:'Алексей',time:'12:36',snippet:replySnippet('@kimi-code сделай «меню» (media:abcdef12)'),id:'11111111-1111-1111-1111-111111111111'};",
        "const msg=replyPrefix(r)+'Меню уже снизу';",
        "out.m=RE_REPLY.exec(msg).slice(1); out.html=renderReplyText(msg);",
        r"out.ch=splitChoices('Где?\nВАРИАНТЫ:\n1. Меню ⋮\n2) Значок\n- Оставить')[1];",
        r"out.none=splitChoices('1. просто список\n2. без маркера')[1];",
        "console.log(JSON.stringify(out));",
    ])
    with tempfile.TemporaryDirectory() as d:        # файл, а не -e: Windows режет кавычки в аргументе
        f = Path(d) / "t.js"
        f.write_text(код, encoding="utf-8")
        p = subprocess.run(["node", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["m"] == ["Поправка", "Алексей", "12:36", '@kimi-code сделай "меню"', "11111111-1111-1111-1111-111111111111"]
    assert 'class="reply-quote"' in out["html"] and "Меню уже снизу" in out["html"]
    assert out["ch"] == ["Меню ⋮", "Значок", "Оставить"]
    assert out["none"] == []                               # обычный нумерованный список — не варианты
