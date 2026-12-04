"""Bound room delivery, and the per-user archive, against PostgreSQL."""

import asyncio
import hashlib
import importlib.util
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, Request

from app.api import room_delivery, user


@pytest.fixture
async def bound_room(monkeypatch):
    dsn = os.getenv("COGCORE_TEST_DB_URL")
    if not dsn:
        pytest.skip("COGCORE_TEST_DB_URL is required")
    owner, guest, room = uuid4(), uuid4(), uuid4()
    member = "fixture-agent-" + str(guest)
    transport = "fixture-transport-" + str(owner)
    token = "fixture-token-" + str(owner)
    guest_key = "fixture-guest-" + str(guest)
    tokens = {"setup": "fixture-setup-token", "crm": "fixture-crm-token", "kimi": "fixture-kimi-token"}
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=6)
    app = FastAPI()
    app.include_router(user.router)
    app.include_router(room_delivery.router)

    async def require_user(request: Request):
        uid = guest if request.headers.get("x-fixture-guest") else owner
        return SimpleNamespace(user_id=str(uid), email=f"{uid}@example.test")

    async def get_pool():
        return pool

    monkeypatch.setattr(user, "require_user", require_user)
    monkeypatch.setattr(user, "get_pool", get_pool)
    monkeypatch.setattr(room_delivery, "get_pool", get_pool)
    monkeypatch.delenv("COGCORE_PRIVATE_MODE", raising=False)
    try:
        for uid in (owner, guest):
            await pool.execute("INSERT INTO accounts(user_id,email) VALUES ($1,$2)", uid, f"{uid}@example.test")
        await pool.executemany("INSERT INTO agent_states(agent_id,owner_user_id) VALUES ($1,$2)",
                               [(member,guest),(transport,owner)])
        await pool.executemany("INSERT INTO agent_keys(api_key,agent_id,owner_user_id) VALUES ($1,$2,$3)",
                               [(token,transport,owner),(guest_key,transport,guest)])
        await pool.execute(
            """
            INSERT INTO rooms(id,name,api_key,created_by,owner_user_id,is_public,room_mode,conductor_agent_id)
            VALUES ($1,'CRM · Test',$2,'fixture',$3,false,'bound_routes','crm')
            """, room, f"fixture-{room}", owner,
        )
        for route_id, secret in tokens.items():
            await pool.execute(
                "INSERT INTO room_participants(room_id,agent_id,platform,last_seen_at) "
                "VALUES ($1,$2,'bound-room-listener',NULL)", room, route_id,
            )
            await pool.execute(
                "INSERT INTO room_bound_routes VALUES ($1,$2,$3,$4,$5)",
                room, route_id, transport, f"Local {route_id}", hashlib.sha256(secret.encode()).hexdigest(),
            )
        await pool.execute("INSERT INTO room_participants(room_id,agent_id) VALUES ($1,$2)",room,member)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://fixture.test") as client:
            yield client, pool, room, token, guest_key, tokens
    finally:
        await pool.execute("DELETE FROM room_bound_routes WHERE room_id=$1", room)
        await pool.execute("DELETE FROM rooms WHERE id=$1", room)
        await pool.execute("DELETE FROM agent_keys WHERE api_key IN ($1,$2)", token, guest_key)
        await pool.execute("DELETE FROM agent_states WHERE agent_id IN ($1,$2)", member, transport)
        await pool.execute("DELETE FROM accounts WHERE user_id IN ($1,$2)", owner, guest)
        await pool.close()


@pytest.mark.asyncio
async def test_archive_is_personal_and_restorable(bound_room):
    client, pool, room, *_ = bound_room
    endpoint = f"/user/rooms/{room}/archive"
    assert (await client.patch(endpoint, json={"archived":True})).json()["archived"] is True
    assert (await client.patch(endpoint, json={"archived":True})).is_success
    assert (await client.get("/user/rooms")).json()["items"] == []
    archived = (await client.get("/user/rooms?archived=true")).json()["items"]
    assert [row["id"] for row in archived] == [str(room)]
    guest_list = (await client.get("/user/rooms",headers={"x-fixture-guest":"1"})).json()["items"]
    assert [row["id"] for row in guest_list] == [str(room)]
    assert (await client.get(f"/user/rooms/{room}/detail")).is_success
    assert (await client.patch(endpoint,json={"archived":False})).is_success
    assert (await client.get("/user/rooms?archived=true")).json()["count"] == 0
    assert (await pool.fetchval("SELECT room_mode FROM rooms WHERE id=$1",room)) == "bound_routes"
    assert (await client.patch(f"/user/rooms/{uuid4()}/archive",json={"archived":True})).status_code == 404


@pytest.mark.asyncio
async def test_bound_route_is_private_and_idempotent(bound_room):
    client, pool, room, key, guest, tokens = bound_room
    route = f"/room-delivery/{room}"
    post = f"/user/rooms/{room}"
    def headers(which, transport=key):
        return {"X-API-Key": transport, "X-Route-Token": tokens[which]}

    empty = await client.post(f"{route}/crm/claim",headers=headers("crm"))
    assert empty.is_success and empty.json()["delivery"] is None
    assert empty.json()["active_until"]
    detail = (await client.get(post+"/detail")).json()
    members = {member["agent_id"]:member for member in detail["participants"]}
    assert members["crm"]["online"] is True and members["crm"]["last_seen"]
    assert members["kimi"]["online"] is False and members["kimi"]["last_seen"] is None
    await pool.execute("UPDATE room_participants SET last_seen_at=now()-interval '181 seconds' "
                       "WHERE room_id=$1 AND agent_id='crm'", room)
    detail = (await client.get(post+"/detail")).json()
    assert next(member for member in detail["participants"] if member["agent_id"]=="crm")["online"] is False
    for path, credential in [
        ("crm",headers("setup")), ("crm",headers("crm",guest)), ("unknown",headers("crm"))
    ]:
        assert (await client.post(f"{route}/{path}/claim",headers=credential)).status_code == 404
    assert (await client.post(f"{route}/crm/claim")).status_code == 401
    assert (await client.patch(post,json={"is_public":True})).status_code == 409
    assert (await client.delete(post)).status_code == 409
    assert (await client.post(post+"/participants/crm/auto-respond",json={"enabled":True})).status_code == 409
    payload = {"text":"Вопрос", "client_message_id":str(uuid4())}
    original, duplicate = await asyncio.gather(*(client.post(post+"/post",json=payload) for _ in range(2)))
    assert original.is_success and original.json() == duplicate.json()
    assert original.json()["target_agent_id"] == "crm"
    parent = original.json()["message_id"]
    assert parent == payload["client_message_id"]
    detail = (await client.get(post+"/detail")).json()
    assert detail["messages"][0]["delivery_state"] == "queued"
    assert detail["messages"][0]["delivery_expires_at"]
    assert (await client.post(post+"/post",json={**payload,"text":"Другая реплика"})).status_code == 409
    assert (await client.post(post+"/post",json={"text":"Старый адресат","target_agent_id":"codex-desktop"})).status_code == 404
    assert (await client.post(f"{route}/kimi/claim",headers=headers("kimi"))).json()["delivery"] is None
    result = {"delivery_id":parent,"text":"Результат"}
    assert (await client.post(f"{route}/crm/reply",json=result,headers=headers("crm"))).status_code == 409
    one,two = await asyncio.gather(*(client.post(f"{route}/crm/claim",headers=headers("crm")) for _ in range(2)))
    assert one.json()["delivery"] == two.json()["delivery"]
    assert one.json()["delivery"]["parent_id"] == parent
    detail = (await client.get(post+"/detail")).json()
    assert detail["messages"][0]["delivery_state"] == "claimed"
    assert detail["messages"][0]["delivery_expires_at"] == one.json()["delivery"]["expires_at"]
    assert (await client.post(f"{route}/kimi/reply",json=result,headers=headers("kimi"))).status_code == 404
    assert (await client.post(f"{route}/crm/reply",json={**result,"from_agent":"kimi"},headers=headers("crm"))).status_code == 422

    first,again = await asyncio.gather(*(client.post(f"{route}/crm/reply",json=result,headers=headers("crm")) for _ in range(2)))
    assert first.is_success and first.json() == again.json()
    assert first.json()["parent_id"] == parent
    assert (await client.post(f"{route}/crm/reply",json={**result,"text":"другое"},headers=headers("crm"))).status_code == 409
    assert (await client.post(f"{route}/crm/claim",headers=headers("crm"))).json()["delivery"] is None
    detail = (await client.get(post+"/detail")).json()
    assert detail["api_key"] is None and detail["is_public"] is False
    assert detail["messages"][1]["parent_id"] == parent
    assert detail["messages"][1]["display_name"] == "Local crm"
    assert len(detail["messages"]) == 2
    assert await pool.fetchval(
        "SELECT count(*) FROM l1_raw_events WHERE domain='agent_inbox' AND raw_payload->'context'->>'room_id'=$1",
        str(room),
    ) == 0
    await pool.execute("UPDATE agent_keys SET revoked_at=now() WHERE api_key=$1",key)
    assert (await client.post(f"{route}/crm/claim",headers=headers("crm"))).status_code == 401


@pytest.mark.asyncio
async def test_claim_keeps_unseen_messages_and_expires_from_first_delivery(bound_room):
    client, pool, room, key, _, tokens = bound_room
    endpoint = f"/room-delivery/{room}/crm/claim"
    headers = {"X-API-Key":key,"X-Route-Token":tokens["crm"]}
    oldest, first, second = [str(uuid4()) for _ in range(3)]
    post = f"/user/rooms/{room}/post"
    for mid in (oldest, first, second):
        assert (await client.post(post,json={"text":"Запрос "+mid,"client_message_id":mid})).is_success
    await pool.execute(
        "UPDATE room_bound_deliveries SET created_at=now()-interval '25 hours' WHERE delivery_id=$1::uuid", oldest,
    )
    await pool.execute(
        "UPDATE room_bound_deliveries SET created_at=now()-interval '3 hours' WHERE delivery_id=$1::uuid", first,
    )
    delivery = (await client.post(endpoint,headers=headers)).json()["delivery"]
    assert delivery["delivery_id"] == first
    assert datetime.fromisoformat(delivery["expires_at"]) - datetime.fromisoformat(delivery["claimed_at"]) == timedelta(minutes=10)
    repeated = (await client.post(endpoint,headers=headers)).json()["delivery"]
    assert repeated == delivery
    await pool.execute(
        "UPDATE room_bound_deliveries SET claimed_at=now()-interval '11 minutes' WHERE delivery_id=$1::uuid", first,
    )
    fresh = (await client.post(endpoint,headers=headers)).json()["delivery"]
    assert fresh["delivery_id"] == second
    late = await client.post(f"/room-delivery/{room}/crm/reply",
                             json={"delivery_id":first,"text":"Поздний ответ"},headers=headers)
    assert late.is_success and late.json()["parent_id"] == first


@pytest.mark.asyncio
async def test_bound_room_key_is_rejected_by_legacy_rooms_service(bound_room, monkeypatch):
    _, pool, room, *_ = bound_room
    path = Path(__file__).resolve().parents[1] / "scripts" / "cognitive-rooms.py"
    spec = importlib.util.spec_from_file_location("legacy_rooms_bound_test", path)
    legacy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(legacy)
    loop = asyncio.get_running_loop()

    def pg(query, params=None):
        rows = asyncio.run_coroutine_threadsafe(pool.fetch(query.replace("%s", "$1"), *params), loop).result(10)
        return [[str(value) if value is not None else "" for value in row] for row in rows], None

    monkeypatch.setattr(legacy, "pg", pg)
    assert await asyncio.to_thread(legacy.get_room_by_key, f"fixture-{room}") is None
    ordinary = uuid4()
    await pool.execute("INSERT INTO rooms(id,name,api_key,created_by) VALUES($1,'Legacy fixture',$2,'fixture')",
                       ordinary, f"fixture-{ordinary}")
    try:
        detail = await asyncio.to_thread(legacy.get_room_by_key, f"fixture-{ordinary}")
        assert detail["room_id"] == str(ordinary)
    finally:
        await pool.execute("DELETE FROM rooms WHERE id=$1",ordinary)
