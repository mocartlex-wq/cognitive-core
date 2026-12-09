"""Owner chat-to-assistant binding with real SQL and independent browser sessions."""
import asyncio
import json
import os
import secrets
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from app.api import user_memory as memory
from app.security import session


@pytest.mark.asyncio
async def test_two_assistants_on_one_connection(monkeypatch, test_account_session):
    pool = await asyncpg.create_pool(os.environ["COGCORE_TEST_DB_URL"], min_size=1, max_size=6)
    monkeypatch.setattr(memory, "get_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(session, "get_pool", AsyncMock(return_value=pool))
    app = FastAPI()
    app.include_router(memory.router)
    owner = test_account_session["user_id"]
    other = uuid4()
    shared = "qa-" + uuid4().hex
    owner_cookie = test_account_session["session_id"]
    other_cookie = secrets.token_hex(32)
    record_ids = []
    base = "https://cabinet.test"
    api = "/user/memory"
    record_path = api + "/records"
    helpers_path = api + "/assistants"

    async def seed(subject, *, source=shared, tenant=owner, **keys):
        rid = uuid4()
        record_ids.append(rid)
        body = {"task": subject, "result": "Original record: " + subject, **keys}
        await pool.execute("""
            INSERT INTO l1_raw_events(id,owner_user_id,source_agent,domain,raw_payload)
            VALUES($1,$2,$3,'work',$4::jsonb)
        """, rid, tenant, source, json.dumps(body))
        return str(rid)

    try:
        await pool.execute("INSERT INTO accounts(user_id,email,email_verified) VALUES($1,$2,true)",
                           other, f"qa-{other}@test.invalid")
        await pool.execute("INSERT INTO sessions(session_id,user_id,expires_at) VALUES($1,$2,now() + interval '1 day')",
                           other_cookie, other)
        first = await seed("First", kind="session_note", chat_id="chat-a", session_id="run-a1", chat_title="Old chat title")
        second = await seed("Second", session_id="chat-a2")
        third = await seed("Third", session_id="chat-b")
        historical = await seed("No chat")
        same_chat_other_connection = await seed("Other connection", source=shared + "-2", chat_id="chat-a")
        same_chat_other_owner = await seed("Other owner", tenant=other, chat_id="chat-a")
        for idx in range(17):
            await seed(f"Later {idx}", session_id="noise")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base,
                                     headers={"Origin": base}) as client:
            client.cookies.set(session.SESSION_COOKIE_NAME, owner_cookie)

            async def bind(record, **body):
                return await client.put(f"{record_path}/{record}/assistant", json=body)

            async def ids(**params):
                res = await client.get(record_path, params=params)
                assert res.status_code == 200
                return {row["id"] for row in res.json()["items"]}

            assert first not in await ids(limit=15)
            raw = await pool.fetchval("SELECT raw_payload::text FROM l1_raw_events WHERE id=$1", first)
            replies = await asyncio.gather(bind(first, name="Surveyor"), bind(first, name="Surveyor"))
            assert [r.status_code for r in replies] == [200, 200]
            alpha = replies[0].json()["id"]
            assert replies[1].json()["id"] == alpha
            assert (await bind(second, assistant_id=alpha)).status_code == 200
            beta_reply = await bind(third, name="Editor")
            assert beta_reply.status_code == 200
            beta = beta_reply.json()["id"]
            assert beta != alpha
            assert (await bind(first, assistant_id=beta)).status_code == 409
            assert (await bind(first, name="Orphan")).status_code == 409
            assert (await bind(historical, assistant_id=alpha)).status_code == 422
            assert (await bind(same_chat_other_owner, name="Foreign")).status_code == 404
            assert {a["name"] for a in (await client.get(helpers_path)).json()["items"]} == {"Surveyor", "Editor"}
            assert await ids(assistant_id=alpha) == {first, second}
            assert await ids(assistant_id=beta) == {third}
            assert await ids(assistant_id=alpha, session_id="chat-a") == {first}
            assert await ids(assistant_id=alpha, session_id="run-a1") == {first}
            assert await ids(session_id="chat-a") == {first, same_chat_other_connection}
            assert (await client.get(f"{record_path}/{historical}")).json()["assistant_id"] is None
            assert (await client.patch(f"{helpers_path}/{alpha}", json={"name":"Surveyor New"},
                                       headers={"Origin":"https://other.invalid"})).status_code == 403
            renamed = await client.patch(f"{helpers_path}/{alpha}", json={"name":"Surveyor New"})
            assert renamed.json() == {"id":alpha, "name":"Surveyor New"}
            new_run = await seed("Resumed", kind="session_note", session_id="run-a2",
                                 chat_id="chat-a", chat_title="New chat title")
            assert await ids(assistant_id=alpha, session_id="chat-a") == {first, new_run}
            for record in (first, second, new_run):
                detail = (await client.get(f"{record_path}/{record}")).json()
                assert detail["assistant_id"] == alpha and detail["assistant_name"] == "Surveyor New"
                assert detail["source_agent"] == shared
            exact = (await client.get(f"{record_path}/{first}")).json()
            assert exact["result"] == "Original record: First" and exact["chat_id"] == "chat-a"
            assert await pool.fetchval("SELECT raw_payload::text FROM l1_raw_events WHERE id=$1", first) == raw

            client.cookies.set(session.SESSION_COOKIE_NAME, other_cookie)
            assert await ids(assistant_id=alpha) == set()
            assert (await client.get(f"{record_path}/{first}")).status_code == 404
            assert (await client.patch(f"{helpers_path}/{alpha}", json={"name":"Foreign"})).status_code == 404
            assert (await bind(same_chat_other_owner, assistant_id=alpha)).status_code == 404
            assert (await client.get(helpers_path)).json() == {"items": []}
    finally:
        await pool.execute("DELETE FROM l1_raw_events WHERE id=ANY($1::uuid[])", record_ids)
        await pool.execute("DELETE FROM accounts WHERE user_id=$1", other)
        await pool.close()
