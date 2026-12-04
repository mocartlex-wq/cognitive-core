"""Independent delivery state and live typing in the owner webchat."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).resolve().parents[1] / "sandbox" / "webchat.html").read_text(encoding="utf-8")


def _func(name: str) -> str:
    matched = re.search(r"\nfunction " + name + r"\(.*?\n}\n", HTML, re.S)
    assert matched, name
    return matched.group(0)


def test_live_typing_consumes_server_snapshot():
    assert "updateTypingBar(d && d.typing)" in _func("paint")
    assert "renderTypingText()" in _func("updateTypingBar")
    assert "showTyping(" not in HTML
    assert "waitingFor" not in HTML


@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_receipts_match_message_id_and_author_independently():
    code = "\n".join([
        "const outgoingReceipts=new Map(), replyWaitMs=600000;",
        "let receiptTimer=null, now=0;",
        "Date.now=()=>now; function setTimeout(fn,delay){return [fn,delay];} function clearTimeout(){}",
        "const roomMembers=[{agent_id:'kim',name:'Kimi'},{agent_id:'gpt',name:'GPT'}];",
        "function personName(id){return id;}",
        _func("outgoingRecipient"), _func("rememberOutgoing"), _func("updateMessageReceipts"),
        "function makeRow(){const row={};",
        "row.ownerDocument={createElement:()=>({dataset:{},replaceWith:x=>{row.badge=x;}})};",
        "row.querySelector=()=>({appendChild:x=>{row.badge=x;}});return row;}",
        "const first=makeRow(), second=makeRow(), third=makeRow();",
        "rememberOutgoing(first,{id:'one',target_agent_id:'kim',created_at:new Date(0)});",
        "rememberOutgoing(second,{id:'two',target_agent_id:'kim',created_at:new Date(0)});",
        "rememberOutgoing(third,{id:'three',text:'@gpt Проверка',created_at:new Date(0)});",
        "updateMessageReceipts([{id:'wrong',parent_id:'one',from_agent:'gpt'},",
        "{id:'sub',parent_id:'one',from_agent:'kim',origin:'standin'},",
        "{id:'answer-two',parent_id:'two',from_agent:'kim'}]);",
        "const result={waiting:first.badge.dataset.state,second:second.badge.dataset.goto,",
        "third:third.badge.textContent,deadline:receiptTimer[1]};",
        "now=600001; receiptTimer[0](); result.expired=first.badge.textContent;",
        "updateMessageReceipts([{id:'answer-one',parent_id:'one',from_agent:'kim'}]);",
        "result.late=first.badge.dataset.goto;",
        "result.explicitRoom=outgoingRecipient({target_agent_id:null,text:'@kim текст'});",
        "console.log(JSON.stringify(result));",
    ])
    proc = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "waiting": "waiting", "second": "answer-two", "third": "GPT · Ждём ответ",
        "deadline": 600000, "expired": "Kimi · Ответ пока не получен",
        "late": "answer-one", "explicitRoom": None,
    }

@pytest.mark.skipif(not shutil.which("node"), reason="нужен node")
def test_first_incremental_message_removes_the_empty_placeholder():
    code = "\n".join([
        "const seen=new Set(), outgoingReceipts=new Map();let lastTs=null, roomKey=null, roomId='fixture';",
        "const roomPeoplePanel={open:false};",
        "const log={children:[], querySelectorAll:()=>[],scrollHeight:1};",
        "const empty={remove:()=>{log.children=log.children.filter(child=>child!==empty);}};",
        "Object.defineProperty(log,'innerHTML',{set:s=>{log.children=s?[empty]:[];}});",
        "log.querySelector=selector=>selector===':scope > .empty'&&log.children.includes(empty)?empty:null;",
        "const render=m=>seen.has(m.id)?false:(seen.add(m.id),log.children.push(m),true);",
        "const updateTypingBar=()=>{},updateRoomPeople=()=>{},updateMessageReceipts=()=>{},свернутьОчередь=()=>{},markSeen=()=>{};",
        _func("paint"),
        "paint({messages:[]},true);paint({messages:[]},false);",
        "const placeholder=log.children[0]===empty;",
        "paint({messages:[{id:'first'}]},false);paint({messages:[{id:'first'}]},false);",
        "paint({messages:[{id:'first'},{id:'second'}]},false);",
        "console.log(JSON.stringify({placeholder,ids:log.children.map(child=>child.id)}));",
    ])
    outcome = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert outcome.returncode == 0, outcome.stderr
    assert json.loads(outcome.stdout) == {"placeholder": True, "ids": ["first", "second"]}
