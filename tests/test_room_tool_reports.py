"""Verify room tool receipts against the real room and credential tables."""

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.api import room_tool_reports as reports


@pytest.fixture
async def tool_room(monkeypatch):
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("COGCORE_TEST_DB_URL is required")
    owner, outsider, room, other_room = (uuid4() for _ in range(4))
    answer, next_answer, proxy, foreign_answer, qwen, old_answer = (uuid4() for _ in range(6))
    keys = {kind: f"tool-fixture-{uuid4()}" for kind in ("owner", "outsider", "orphan", "wrong", "revoked")}
    wrong_agent = f"tool-test-{uuid4()}"
    now = datetime.now(timezone.utc)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3)
    async with pool.acquire() as conn:
        await conn.executemany("INSERT INTO accounts (user_id, email) VALUES ($1, $2)",
                              [(uid, f"{uid}@example.test") for uid in (owner, outsider)])
        inserted_codex = await conn.fetchval(
            "INSERT INTO agent_states (agent_id) VALUES ('codex-desktop') ON CONFLICT DO NOTHING RETURNING agent_id"
        )
        await conn.execute("INSERT INTO agent_states (agent_id) VALUES ($1)", wrong_agent)
        await conn.executemany("INSERT INTO agent_keys (api_key, agent_id, owner_user_id, revoked_at) VALUES ($1,$2,$3,$4)", [
            (keys["owner"], "codex-desktop", owner, None),
            (keys["outsider"], "codex-desktop", outsider, None),
            (keys["orphan"], "codex-desktop", None, None),
            (keys["wrong"], wrong_agent, owner, None),
            (keys["revoked"], "codex-desktop", owner, now),
        ])
        await conn.executemany(
            "INSERT INTO rooms (id, name, created_by, api_key, owner_user_id) VALUES ($1,'Test tool room','fixture',$2,$3)",
            [(room, f"t-{room}", owner), (other_room, f"t-{other_room}", outsider)],
        )
        await conn.executemany("INSERT INTO room_participants (room_id,agent_id) VALUES ($1,$2)", [
            (room, "kimi-code"), (room, "deepseek"), (room, "qwen"), (room, "codex-desktop"),
            (other_room, "kimi-code"),
        ])
        await conn.executemany(
            "INSERT INTO room_messages (id,room_id,from_agent,text,msg_type,metadata,created_at) "
            "VALUES ($1,$2,$3,'Fixture answer','answer',$4::jsonb,$5)", [
                (answer, room, "kimi-code", '{}', now),
                (next_answer, room, "kimi-code", '{}', now),
                (proxy, room, "kimi-code", '{"origin":"standin"}', now),
                (foreign_answer, other_room, "kimi-code", '{}', now),
                (qwen, room, "qwen", '{}', now),
                (old_answer, room, "kimi-code", '{}', now - timedelta(days=31)),
            ],
        )

    async def get_pool():
        return pool

    async def user_session(request: Request):
        value = request.headers.get("X-Test-Owner")
        if value not in ("owner", "outsider"):
            raise HTTPException(401)
        return SimpleNamespace(user_id=str(owner if value == "owner" else outsider))

    monkeypatch.setattr(reports, "get_pool", get_pool)
    app = FastAPI()
    app.include_router(reports.router)
    app.dependency_overrides[reports.require_user] = user_session
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            yield SimpleNamespace(
                cli=client, pool=pool, keys=keys, owner=owner, now=now,
                room=room, path=f"/user/rooms/{room}/tool-reports",
                other_path=f"/user/rooms/{other_room}/tool-reports", answer=answer,
                next_answer=next_answer, proxy=proxy, foreign_answer=foreign_answer,
                qwen=qwen, old_answer=old_answer,
            )
    finally:
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM agent_keys WHERE api_key = ANY($1::text[])", list(keys.values()))
            await conn.execute("DELETE FROM agent_states WHERE agent_id = ANY($1::text[])",
                               [wrong_agent, *([inserted_codex] if inserted_codex else [])])
            await conn.execute("DELETE FROM rooms WHERE id = ANY($1::uuid[])", [room, other_room])
            await conn.execute("DELETE FROM accounts WHERE user_id = ANY($1::uuid[])", [owner, outsider])
        await pool.close()


def inventory(now, **updates):
    return {
        "agent_id": "kimi-code", "profile": "kimi-local", "observed_at": now.isoformat(),
        "tools": ["Read", "Grep"], "skills": [], "coverage": "complete", "event_coverage": "partial",
        **updates,
    }


def event(now, answer, **updates):
    return {
        "call_id": str(uuid4()), "agent_id": "kimi-code", "source_id": str(answer),
        "tool": "Read", "at": now.isoformat(), "status": "ok", **updates,
    }


@pytest.mark.asyncio
async def test_reports_require_the_bound_db_key_and_owner_session(tool_room):
    f = tool_room
    payload = {"profiles": [inventory(f.now)]}
    for kind, expected in {
        "missing": 401, "unregistered": 401, "outsider": 403, "orphan": 403, "wrong": 403, "revoked": 401,
    }.items():
        headers = {"X-Test-Owner": "owner", "X-Owner-User-Id": str(f.owner)}
        if kind != "missing":
            headers["X-API-Key"] = f.keys.get(kind, "unregistered-fixture-key")
        response = await f.cli.post(f.path, json=payload, headers=headers)
        assert response.status_code == expected

    bridge_headers = {"X-API-Key": f.keys["owner"]}
    assert (await f.cli.post(f.other_path, headers=bridge_headers, json=payload)).status_code == 403
    assert (await f.cli.post(f.path, headers=bridge_headers, json=payload)).status_code == 200
    assert (await f.cli.get(f.path, headers=bridge_headers)).status_code == 401
    assert (await f.cli.get(f.path, headers={"X-Test-Owner": "outsider"})).status_code == 403
    own = await f.cli.get(f.path, headers={"X-Test-Owner": "owner"})
    assert own.headers["Cache-Control"] == "no-store"
    assert own.json()["profiles"][0]["tools"] == [
        {"id": "Read", "label": "Чтение файлов"}, {"id": "Grep", "label": "Поиск по тексту"},
    ]


@pytest.mark.asyncio
async def test_reports_expire_and_retries_do_not_extend_freshness(tool_room):
    f = tool_room
    bridge = {"X-API-Key": f.keys["owner"]}
    owner = {"X-Test-Owner": "owner"}
    manifest = inventory(f.now)
    response = await f.cli.post(f.path, headers=bridge, json={"profiles": [manifest]})
    assert response.status_code == 200
    profile = (await f.cli.get(f.path, headers=owner)).json()["profiles"][0]
    assert datetime.fromisoformat(profile["expires_at"]) - datetime.fromisoformat(profile["observed_at"]) == reports.FRESHNESS
    same = await f.cli.post(f.path, headers=bridge, json={"profiles": [manifest]})
    assert same.status_code == 200
    older = inventory(f.now - timedelta(seconds=2), tools=["Glob"])
    assert (await f.cli.post(f.path, headers=bridge, json={"profiles": [older]})).status_code == 200
    assert (await f.cli.get(f.path, headers=owner)).json()["profiles"] == [profile]
    await f.pool.execute("UPDATE room_tool_profiles SET expires_at = NOW() - INTERVAL '1 second' WHERE room_id=$1", f.room)
    assert (await f.cli.get(f.path, headers=owner)).json() == {"profiles": []}
    stale = inventory(f.now - timedelta(seconds=181))
    response = await f.cli.post(f.path, headers=bridge, json={"profiles": [stale]})
    assert response.status_code == 200 and response.json()["profiles"] == 0
    assert (await f.cli.get(f.path, headers=owner)).json() == {"profiles": []}


@pytest.mark.asyncio
async def test_verified_calls_are_idempotent_and_linked_to_exact_reply(tool_room):
    f = tool_room
    bridge = {"X-API-Key": f.keys["owner"]}
    owner = {"X-Test-Owner": "owner"}
    call = event(f.now - timedelta(minutes=10), f.answer)
    for _ in range(2):
        response = await f.cli.post(f.path, json={"events": [call]}, headers=bridge)
        assert response.status_code == 200
    different = {**call, "status": "error"}
    rolled_back = event(f.now, f.next_answer)
    response = await f.cli.post(f.path, json={"events": [rolled_back, different]}, headers=bridge)
    assert response.status_code == 409
    answer = await f.cli.get(f.path, params={"source_id": f.answer}, headers=owner)
    assert answer.json() == {"events": [{**call, "label": "Чтение файлов", "at": answer.json()["events"][0]["at"]}],
                             "has_more": False}
    adjacent = await f.cli.get(f.path, params={"source_id": f.next_answer}, headers=owner)
    assert adjacent.json() == {"events": [], "has_more": False}
    assert (await f.cli.get(f.path, params={"source_id": f.foreign_answer}, headers=owner)).status_code == 404

    for target in (f.foreign_answer, f.proxy, f.qwen, uuid4()):
        reply = await f.cli.post(f.path, json={"events": [event(f.now, target)]}, headers=bridge)
        assert reply.status_code == 422
    older = event(f.now - timedelta(days=31), f.old_answer)
    assert (await f.cli.post(f.path, json={"events": [older]}, headers=bridge)).status_code == 422
    await f.pool.execute("UPDATE room_tool_events SET at = NOW() - INTERVAL '31 days' WHERE room_id=$1", f.room)
    expired = await f.cli.get(f.path, params={"source_id": f.answer}, headers=owner)
    assert expired.json() == {"events": [], "has_more": False}


@pytest.mark.asyncio
async def test_capability_payload_has_a_closed_vocabulary(tool_room):
    f = tool_room
    bridge = {"X-API-Key": f.keys["owner"]}
    for profile in (
        inventory(f.now, tools=["Read", "tool-with-arguments"]), inventory(f.now, skills=["arbitrary"]),
        inventory(f.now, skills=["playwright-cli"]),
        inventory(f.now, tools=["Read", "Read"]), inventory(f.now, profile="qwen-text"),
        inventory(f.now, observed_at=f.now.replace(tzinfo=None).isoformat()),
        inventory(f.now, observed_at=int(f.now.timestamp())),
        inventory(f.now, observed_at=str(int(f.now.timestamp()))),
    ):
        response = await f.cli.post(f.path, json={"profiles": [profile]}, headers=bridge)
        assert response.status_code == 422
    for call in (event(f.now, f.answer, args={"path": "test"}), event(f.now, f.answer, status="started")):
        response = await f.cli.post(f.path, json={"events": [call]}, headers=bridge)
        assert response.status_code == 422
    qwen = inventory(f.now, agent_id="qwen", profile="qwen-text", tools=[], event_coverage="none")
    assert (await f.cli.post(f.path, json={"profiles": [qwen]}, headers=bridge)).status_code == 200
    skills = ["agent-tooling-review", "frontend-design", "webapp-testing", "playwright-cli"]
    codex = inventory(f.now, agent_id="codex-desktop", profile="codex-desktop",
                      tools=[], skills=skills, coverage="partial")
    assert (await f.cli.post(f.path, json={"profiles": [codex]}, headers=bridge)).status_code == 200
    profiles = (await f.cli.get(f.path, headers={"X-Test-Owner": "owner"})).json()["profiles"]
    codex_report = next(profile for profile in profiles if profile["agent_id"] == "codex-desktop")
    assert [skill["id"] for skill in codex_report["skills"]] == skills
    assert codex_report["skills"][1]["label"] == "Дизайн интерфейсов"
    assert codex_report["tools"] == []
