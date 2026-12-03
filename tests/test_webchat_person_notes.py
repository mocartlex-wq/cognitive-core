"""Комментарии владельца к участникам (03.12: «дай возможность комментарии к названиям
давать, для понимания», «и что бы в чате их было видно»)."""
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


def test_note_shown_in_panel_chat_and_chips():
    assert "room-person-edit" in HTML and "data-note=" in HTML          # кнопка ✎ в панели
    assert "room-person-notebox" in HTML and "room-person-note-input" in HTML
    assert "who-note" in HTML and "personNote(m.from_agent)" in HTML     # подпись в чате
    assert "rcp-note" in _func("renderRecipients")                       # чипы «Кому»
    assert "beginPersonNote(b)" in HTML and "finishPersonNote(event.key==='Enter',true)" in HTML
    assert "prompt(" not in _func("beginPersonNote")


@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_note_store_roundtrip():
    код = "\n".join([
        "const mem={}; const localStorage={getItem:k=>mem[k]??null,setItem:(k,v)=>{mem[k]=String(v)}};",
        "const NOTES_KEY='chat-person-notes';",
        _func("personNotes"), _func("personNote"), _func("setPersonNote"),
        "const out={};",
        "out.a=setPersonNote('kimi-code','  кодер, фронт  '); out.b=personNote('kimi-code');",
        "out.long=setPersonNote('qwen','x'.repeat(200)).length;",
        "setPersonNote('kimi-code',''); out.c=personNote('kimi-code');",
        "mem[NOTES_KEY]='не json'; out.d=personNote('qwen');",
        "console.log(JSON.stringify(out));",
    ])
    r = subprocess.run(["node", "-e", код], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out == {"a": "кодер, фронт", "b": "кодер, фронт", "long": 80, "c": "", "d": ""}
